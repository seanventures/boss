"""The facade: one `route()` for every model call BOSS makes, at its boundary.

    RouteRequest ─▶ (a) classify ─▶ (b) policy: pins ▸ floors ▸ budget ▸ escalation
                 ─▶ (c) select a source ─▶ RouteDecision (recorded by store.record)

Pure over a `Snapshot` (policy, sources with headroom, budget state, job pins), which `store`
loads once per project per TTL. In Fixed mode the decision IS the legacy resolution the caller
hands in (`RouteRequest.legacy`), recorded with its reason — so an untouched install routes
exactly as before, by construction (Decision 2).
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping, Optional

from .classifier import CLASSIFIER, Classification, Classifier, TaskSignal
from .escalation import EscalationLedger
from .headroom import Headroom
from .outcomes import format_priors_for_classifier, recommend_from_priors
from .policy import (
    LOCAL_ENGINES, RoutingPolicy, Target, default_strong_model, model_tier,
)
from .selection import METERED_KINDS, SourceState, engine_label, select, tier_of
from .tiers import (
    BALANCED, CODING_STEPS, FAST, FAST_SHADOW_STAGES, FRONTIER, LEGACY_CLASS, MECHANICAL_STEPS,
    TIER_LABELS, TIERS, at_least, down, job_for, rank, step_label,
)

KINDS = ("build_stage", "workflow_step", "agent", "chat", "decision", "panel", "research")


@dataclass(frozen=True)
class LegacyRoute:
    """What the pre-router code would have chosen — Fixed mode's whole answer."""

    engine: str
    model: Optional[str]
    why: str
    model_class: Optional[str] = None      # low_cost | strong
    flags: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RouteRequest:
    kind: str
    step: str
    project_id: Optional[str] = None
    unit_id: Optional[str] = None
    role: Optional[str] = None
    text: str = ""
    spec: Optional[dict] = None
    task_kind: Optional[str] = None
    repo_files: Optional[int] = None
    risk_tier: Optional[int] = None
    attempt: int = 0
    #: A pin on the task itself (`model_config`): spend-cap failover and experiments write it.
    task_pin: Optional[Target] = None
    #: An Agent Studio model policy: {"selection_mode": router|pinned|local, "pinned_model"}.
    agent_policy: Optional[Mapping[str, Any]] = None
    #: Fixed mode's answer, computed lazily (only Fixed mode asks).
    legacy: Optional[Callable[[], LegacyRoute]] = None
    #: An experiment arm or an explicit per-run choice of mode.
    mode_override: Optional[str] = None
    #: Step names whose escalation counts also apply here (implement ↔ solo).
    aliases: tuple[str, ...] = ()
    #: A multi-turn session (an agent run) keeps the model it started on: store.route looks up
    #: the unit's last route and passes it here, so a resumed session is never switched.
    sticky: bool = False
    session_pin: Optional[Target] = None
    #: Which workflow step / panel phase this is, for "Why this model" (not used to route).
    ref: Optional[str] = None
    #: Floors this unit adds to the policy's: a build's own profile (a task that asked for
    #: `strict` gets strict's floors, whatever the project's default preset is).
    extra_floors: tuple = ()
    #: The operator's Setup pin for the job this step belongs to ("Who does what"), with its
    #: words for the record. Unlike a snapshot job pin it is always a hard pin (no floor
    #: raises it): the operator named the model for this job, a profile lane never overrides it.
    job_pin: Optional[Target] = None
    job_pin_label: str = ""
    #: The Hard problems pin: what an ESCALATED step runs on instead of the Build/Review pin.
    hard_pin: Optional[Target] = None
    hard_pin_label: str = ""
    #: A SOFT pin for this step (a profile's explicit step model): tried first within the tier.
    preferred: Optional[Target] = None
    #: The tier the CALLER asks for, as a need, never a model name (a cheap analysis call asks
    #: for Fast). Smart: it replaces the classifier's answer; floors and sensitive work still
    #: raise it. Fixed: the legacy engine's model at that tier when the policy or the engine
    #: names one, else the legacy model as it was.
    tier: Optional[str] = None
    #: BOSSAPP-780: warm session context size (tokens), whether a same-model warm fix was already
    #: tried, and the current effort level — for cache-aware escalation and effort-first lever.
    warm_context_tokens: int = 0
    warm_fix_attempted: bool = False
    current_effort: Optional[str] = None
    #: BOSSAPP-781: repository full name (optional) for repo-scoped outcome priors.
    repo: Optional[str] = None

    reasoning_effort: Optional[str] = None

    def signal(self, *, prior_hint: str = "") -> TaskSignal:
        return TaskSignal(kind=self.kind, step=self.step, text=self.text,
                          task_kind=self.task_kind, repo_files=self.repo_files,
                          risk_tier=self.risk_tier, spec=self.spec,
                          prior_hint=prior_hint)


@dataclass(frozen=True)
class ShadowDecision:
    """Counterfactual Smart (or Fast-stage) route logged alongside the acting decision without
    affecting execution (BOSSAPP-779 / BOSSAPP-781)."""

    tier: str
    engine: str
    model: Optional[str]
    reason: str
    classified_tier: Optional[str] = None
    classifier: Optional[str] = None
    confidence: Optional[float] = None
    rules: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "tier_label": TIER_LABELS.get(self.tier, self.tier),
            "engine": self.engine,
            "model": self.model,
            "reason": self.reason,
            "classified_tier": self.classified_tier,
            "classifier": self.classifier,
            "confidence": round(self.confidence, 3) if self.confidence is not None else None,
            "rules": list(self.rules),
        }


@dataclass(frozen=True)
class RouteDecision:
    id: str
    mode: str
    kind: str
    step: str
    tier: str
    engine: str
    model: Optional[str]
    reason: str
    why: tuple[str, ...]
    classified_tier: Optional[str] = None
    classification: Optional[Classification] = None
    rules: tuple[str, ...] = ()
    source_id: Optional[str] = None
    source_kind: str = ""
    escalation: Optional[str] = None
    escalation_signal: Optional[str] = None
    role: Optional[str] = None
    unit_id: Optional[str] = None
    project_id: Optional[str] = None
    ref: Optional[str] = None
    fallback: bool = False
    moved_by_headroom: bool = False
    budget_lite: bool = False
    latency_ms: float = 0.0
    headroom: Optional[Mapping[str, Any]] = None
    #: Nothing may take this work; `refusal` says why and what fixes it. Callers refuse the call.
    refused: bool = False
    refusal: str = ""
    #: Obeyed even in Fixed mode (an Agent Studio Local/Pinned policy).
    binding: bool = False
    #: A refusal that is only temporary (a source's breaker is open): ask again in this long.
    #: A build stage waits and asks again (failover.wait_for_route) instead of failing.
    retry_after_s: Optional[float] = None
    #: BOSSAPP-780: optional per-stage effort lever and cache-loss pricing on escalation.
    effort: Optional[str] = None
    escalation_strategy: Optional[str] = None
    cache_loss_usd_micros: Optional[int] = None
    #: BOSSAPP-779/781: counterfactual Smart (or Fast-stage) decision logged without acting.
    shadow: Optional[ShadowDecision] = None

    @property
    def label(self) -> str:
        name = engine_label(self.engine) if self.engine else "no model"
        return f"{name} · {self.model}" if self.model else name

    @property
    def metered(self) -> bool:
        return self.source_kind in ("metered", "env", "typesafe")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "mode": self.mode, "kind": self.kind, "step": self.step,
            "step_label": step_label(self.step), "tier": self.tier,
            "tier_label": TIER_LABELS.get(self.tier, self.tier),
            "classified_tier": self.classified_tier,
            "classifier": self.classification.classifier if self.classification else None,
            "confidence": round(self.classification.confidence, 3)
            if self.classification else None,
            "classification": self.classification.to_dict() if self.classification else None,
            "engine": self.engine, "model": self.model, "label": self.label,
            "source_id": self.source_id, "source_kind": self.source_kind,
            "rules": list(self.rules), "reason": self.reason, "why": list(self.why),
            "escalation": self.escalation, "escalation_signal": self.escalation_signal,
            "role": self.role, "unit_id": self.unit_id, "ref": self.ref,
            "fallback": self.fallback,
            "moved_by_headroom": self.moved_by_headroom, "budget_lite": self.budget_lite,
            "latency_ms": round(self.latency_ms, 3), "headroom": dict(self.headroom or {}),
            "refused": self.refused, "refusal": self.refusal, "binding": self.binding,
            "retry_after_s": self.retry_after_s,
            "effort": self.effort,
            "escalation_strategy": self.escalation_strategy,
            "cache_loss_usd_micros": self.cache_loss_usd_micros,
            "shadow": self.shadow.to_dict() if self.shadow else None,
        }


@dataclass
class Snapshot:
    """Everything a route reads, loaded once per project per TTL (store.snapshot)."""

    project_id: Optional[str]
    policy: RoutingPolicy
    sources: Mapping[str, SourceState]
    budget_state: str = "green"
    #: job -> (engine, model or None): the "Who does what" rows the operator set.
    job_pins: Mapping[str, tuple[str, Optional[str]]] = field(default_factory=dict)
    jev_state: str = "absent"
    settings: Any = None
    loaded_at: float = field(default_factory=time.monotonic)
    #: Builds the Jev decider / cheap-model decider on demand (store wires them).
    jev_factory: Optional[Callable[[], Any]] = None
    model_factory: Optional[Callable[[], Any]] = None
    #: BOSSAPP-781: empirical stage-outcome priors keyed by (task_type, stage, tier).
    outcome_priors: Mapping[tuple[str, str, str], Any] = field(default_factory=dict)


def _parse_pin(value: Any, default_engine: Optional[str]) -> Optional[Target]:
    text = str(value or "").strip()
    if not text:
        return None
    if ":" in text:
        from ..harness_registry import split_engine_model

        engine, model = split_engine_model(text)
        if engine:
            return Target(engine, model)
        # `llama3.1:8b` is the model. It stays on the engine the pin was given
        # with, instead of becoming an engine named llama3.1 (BOSSAPP-1023).
        text = model or text
    return Target((default_engine or "").lower(), text) if default_engine else None


class Router:
    """Stateless apart from a per-unit memo (so a step routed twice with the same answer keeps
    one route id) and the shared classifier cache."""

    def __init__(self, classifier: Classifier = CLASSIFIER):
        self.classifier = classifier
        self._memo: dict[tuple[str, str, str], RouteDecision] = {}
        self._lock = threading.Lock()

    # ── public ──────────────────────────────────────────────────────────────────────────────
    def route(self, request: RouteRequest, snapshot: Snapshot, *,
              ledger: Optional[EscalationLedger] = None) -> RouteDecision:
        started = time.perf_counter()
        mode = (request.mode_override or snapshot.policy.mode or "fixed").lower()
        agent_mode = _agent_mode(request)
        agent_harness = _agent_harness(request)
        if mode == "shadow" and agent_mode not in ("local", "pinned") and not agent_harness:
            # SHADOW MODE (BOSSAPP-779): act strictly on the Fixed decision (zero behavioral risk),
            # while computing and logging the counterfactual Smart decision beside it.
            decision = _with(self._fixed(request, snapshot), mode="shadow")
            try:
                smart_cf = self._smart(request, snapshot, ledger)
                shadow = ShadowDecision(
                    tier=smart_cf.tier,
                    engine=smart_cf.engine,
                    model=smart_cf.model,
                    reason=smart_cf.reason,
                    classified_tier=smart_cf.classified_tier,
                    classifier=smart_cf.classification.classifier
                    if smart_cf.classification else None,
                    confidence=smart_cf.classification.confidence
                    if smart_cf.classification else None,
                    rules=smart_cf.rules,
                )
                note = (f"Shadow Smart would pick: {TIER_LABELS.get(shadow.tier, shadow.tier)} · "
                        f"{smart_cf.label}")
                decision = _with(
                    decision, shadow=shadow,
                    why=(*decision.why, note),
                    rules=(*decision.rules, "shadow"),
                )
            except Exception:  # noqa: BLE001 — shadow failure must never break Fixed execution
                decision = _with(decision, rules=(*decision.rules, "shadow_fallback"))
        elif mode != "smart" and agent_mode not in ("local", "pinned") and not agent_harness:
            decision = self._fixed(request, snapshot)
        else:
            decision = self._smart(request, snapshot, ledger)
            if mode != "smart":
                # LOCAL MEANS LOCAL, IN FIXED MODE TOO: an Agent Studio Local/Pinned policy
                # (including a pinned harness/engine, BOSSAPP-938) is obeyed in both Fixed and Smart.
                decision = _with(decision, mode="fixed", binding=True,
                                 rules=decision.rules + ("agent_policy",))
        decision = _with(decision, latency_ms=(time.perf_counter() - started) * 1000,
                         ref=request.ref)
        return self._remember(decision)

    def forget(self, unit_id: Optional[str]) -> None:
        with self._lock:
            for key in [k for k in self._memo if k[0] == (unit_id or "")]:
                self._memo.pop(key, None)

    # ── Fixed: the legacy answer, recorded ─────────────────────────────────────────────────
    def _fixed(self, request: RouteRequest, snapshot: Snapshot) -> RouteDecision:
        legacy = request.legacy() if request.legacy else LegacyRoute("", None, "no resolver")
        model = legacy.model
        why = [f"Fixed: {legacy.why}"]
        rules: tuple[str, ...] = ("fixed",)
        # BOSSAPP-779: bind the `strong` lane to a real frontier model by default so review and
        # security floors hold in Fixed mode too (preventing 0-Opus reviews when strong_model is
        # unset). Explicit pins (legacy.model already set) are preserved unchanged.
        if not model and legacy.model_class == "strong" and legacy.engine:
            from .compat import fits

            frontier_default = default_strong_model(legacy.engine, snapshot.policy)
            if frontier_default and fits(legacy.engine, frontier_default):
                model = frontier_default
                why.append(f"Strong lane bound to frontier default: "
                           f"{engine_label(legacy.engine)} · {frontier_default}")
                rules += ("strong_lane_frontier",)
        if request.tier in TIERS and legacy.engine:
            from .selection import _model_on

            # THE CALLER ASKED FOR A TIER: the same engine and source, that tier's model.
            asked = _model_on(snapshot.policy, legacy.engine, request.tier)
            if asked and asked != model:
                model = asked
                why.append(f"Asked for {TIER_LABELS[request.tier]}: "
                           f"{engine_label(legacy.engine)} · {asked}")
                rules += ("asked_tier",)
        tier = model_tier(legacy.engine, model) \
            or LEGACY_CLASS.get(legacy.model_class or "", None) or BALANCED
        state = snapshot.sources.get(legacy.engine)
        if legacy.flags.get("budget_lite"):
            why.append("Budget pressure: strong → low-cost lane")
        if legacy.flags.get("escalated"):
            why.append("Escalated to the hard-problems lane")
        return RouteDecision(
            id=_new_id(), mode="fixed", kind=request.kind, step=request.step, tier=tier,
            engine=legacy.engine, model=model, reason=why[0], why=tuple(why),
            rules=rules, source_id=state.source_id if state else None,
            source_kind=state.kind if state else "", role=request.role,
            unit_id=request.unit_id, project_id=request.project_id or snapshot.project_id,
            budget_lite=bool(legacy.flags.get("budget_lite")),
            escalation="hard-problems lane" if legacy.flags.get("escalated") else None,
            escalation_signal="final_attempt" if legacy.flags.get("escalated") else None,
            headroom=state.headroom.to_dict() if state else None)

    # ── Smart ──────────────────────────────────────────────────────────────────────────────
    def _smart(self, request: RouteRequest, snapshot: Snapshot,
               ledger: Optional[EscalationLedger]) -> RouteDecision:
        policy = snapshot.policy
        why: list[str] = []
        rules: list[str] = []
        job = job_for(request.kind, request.step)

        # (a) what the task needs (with empirical outcome priors fed to classifier context)
        jev = snapshot.jev_factory() if (snapshot.jev_state == "ready"
                                          and snapshot.jev_factory) else None
        prior_hint = (format_priors_for_classifier(
            snapshot.outcome_priors, step=request.step, task_type=request.task_kind)
            if policy.use_outcome_priors and snapshot.outcome_priors else "")
        c = self.classifier.classify(request.signal(prior_hint=prior_hint), policy.classifier,
                                     jev=jev, jev_state=snapshot.jev_state,
                                     model=snapshot.model_factory)
        tier = c.tier
        judge = {"rules": "built-in rules", "jev": "Jev", "model": "a Fast model"}.get(
            c.classifier, c.classifier)
        source = f"{judge}, {round(c.confidence * 100)}% sure"
        why.append(f"Task: {c.reason} → {TIER_LABELS[c.tier]} ({source})"
                   + (f" — {c.fallback_note}" if c.fallback_note else ""))
        rules.append(f"classified:{c.classifier}")
        if request.step in MECHANICAL_STEPS and rank(tier) > 0 and not c.sensitive:
            tier = down(tier)
            why.append(f"{step_label(request.step)} is mechanical → {TIER_LABELS[tier]}")
            rules.append("mechanical")
        if request.tier in TIERS and request.tier != tier:
            tier = request.tier
            why.append(f"Asked for {TIER_LABELS[tier]} by the caller")
            rules.append("asked_tier")

        # (b) floors
        floor, floors = policy.floor_for(kind=request.kind, step=request.step, role=request.role,
                                         job=job, task_kind=request.task_kind)
        extra = [replace(f, label=f"{f.describe()} (this build's profile)")
                 for f in request.extra_floors
                 if f.matches(kind=request.kind, step=request.step, role=request.role, job=job,
                              task_kind=request.task_kind)]
        if extra:
            floors = list(floors) + extra
            floor = max((f.tier for f in floors), key=rank)
        if c.sensitive and request.kind != "chat":
            floor = FRONTIER if not floor else max((floor, FRONTIER), key=rank)
        # (b2) empirical stage-outcome priors (BOSSAPP-781): route down where a cheaper tier holds
        # pass rate, up where the current tier underperforms — never below floors or sensitive work.
        if policy.use_outcome_priors and snapshot.outcome_priors and request.tier is None:
            rec = recommend_from_priors(
                snapshot.outcome_priors, step=request.step, task_type=request.task_kind,
                current_tier=tier, sensitive=c.sensitive, floor=floor)
            if rec is not None and rec.to_tier != tier:
                why.append(rec.reason)
                rules.append(f"outcome_prior:{rec.direction}")
                tier = rec.to_tier
        if floor and rank(floor) > rank(tier):
            top = max(floors, key=lambda f: rank(f.tier)) if floors else None
            why.append(f"Floor: {top.describe()} ≥ {TIER_LABELS[floor]}" if top is not None
                       else f"Floor: sensitive work ≥ {TIER_LABELS[floor]}")
            rules.append("floor")
            tier = floor

        # (b) budget pressure — never below a floor
        budget_lite = False
        drop = int(policy.budget.get(snapshot.budget_state, 0) or 0)
        if drop and not request.task_pin:
            lowered = at_least(down(tier, drop), floor)
            if lowered != tier:
                why.append(f"Budget {snapshot.budget_state}: {TIER_LABELS[tier]} → "
                           f"{TIER_LABELS[lowered]}")
                rules.append("budget")
                tier, budget_lite = lowered, True

        # (d) escalation, at this boundary (BOSSAPP-780: cache-aware warm fix & effort lever)
        escalation = None
        effort: Optional[str] = None
        escalation_strategy: Optional[str] = None
        cache_loss_usd_micros: Optional[int] = None
        if ledger is not None:
            aliases = request.aliases or (tuple(CODING_STEPS - {request.step})
                                          if request.step in CODING_STEPS else ())
            if request.warm_context_tokens > 0 or request.current_effort is not None:
                cur_targets = policy.targets(tier)
                nxt_targets = policy.targets(FRONTIER)
                plan = ledger.plan_escalation(
                    request.step, tier, policy.escalation,
                    steps_alias=aliases,
                    warm_context_tokens=request.warm_context_tokens,
                    warm_fix_attempted=request.warm_fix_attempted,
                    current_effort=request.current_effort,
                    current_model=(cur_targets[0].model or "") if cur_targets else "",
                    target_model=(nxt_targets[0].model or "") if nxt_targets else "",
                )
                if plan.action in ("warm_fix", "effort_bump"):
                    effort = plan.effort
                    escalation_strategy = plan.action
                    cache_loss_usd_micros = 0
                    why.append(plan.reason)
                    rules.append(f"escalation:{plan.action}")
                elif plan.action == "tier_escalation" and plan.escalation is not None:
                    escalation = plan.escalation
                    effort = plan.effort
                    escalation_strategy = "tier_escalation"
                    cache_loss_usd_micros = plan.cache_loss_usd_micros
                    why.append(f"Escalated: {escalation.describe()}"
                               + (f" (cache switch ~${cache_loss_usd_micros / 1e6:.3f})"
                                  if cache_loss_usd_micros else ""))
                    rules.append(f"escalation:{escalation.signal}")
                    tier = escalation.tier
            else:
                escalation = ledger.escalate(request.step, tier, policy.escalation,
                                             steps_alias=aliases)
                if escalation is not None:
                    escalation_strategy = "tier_escalation"
                    why.append(f"Escalated: {escalation.describe()}")
                    rules.append(f"escalation:{escalation.signal}")
                    tier = escalation.tier

        # Pins (Decision 5). HARD: the session's own model, a task pin, an agent pin, a job
        # marked "Always use". SOFT (a preference): any other job pin, a profile's step pin —
        # tried first, but headroom and exhaustion can move it, and a floor raises it.
        hard: Optional[Target] = None
        engine_pin: Optional[str] = None
        preferred: Optional[Target] = request.preferred
        allowed: Optional[set[str]] = None
        strict = False
        hard_is_job = False
        # BUDGET RED: no new metered spend — a session, an agent pin and an "Always" job pin
        # included (Decision 16). A task pin is exempt: spend-cap failover writes it.
        no_metered = snapshot.budget_state == "red" and not request.task_pin
        session = request.session_pin
        if session and session.engine:
            problem = _blocked(session, snapshot, no_metered=no_metered)
            if problem is None:
                hard = session
                why.append("Same model for the whole session (prompt cache)")
                rules.append("pin:session")
            else:
                why.append(f"The session's model can't run now ({problem}); a new session")
                rules.append("session_broken")
        agent_mode = _agent_mode(request)
        agent_harness = _agent_harness(request)
        if hard is not None:
            pass
        elif request.task_pin and request.task_pin.engine:
            hard = request.task_pin if request.task_pin.model else None
            engine_pin = None if hard else request.task_pin.engine
            why.append(f"Pinned on the task: {engine_label(request.task_pin.engine)}")
            rules.append("pin:task")
        elif agent_mode == "pinned" or (agent_harness and agent_mode != "local"):
            default_eng = agent_harness or (snapshot.job_pins.get(job) or ("claude_code", None))[0]
            pinned = _parse_pin((request.agent_policy or {}).get("pinned_model"), default_eng)
            if agent_harness and pinned and pinned.model:
                hard = Target(agent_harness, pinned.model)
                why.append(
                    f"Pinned on the agent: {engine_label(agent_harness)} · {pinned.model}"
                )
                rules.extend(["pin:agent", "pin:agent_harness"])
            elif agent_harness:
                engine_pin = agent_harness
                why.append(f"Pinned harness on the agent: {engine_label(agent_harness)}")
                rules.append("pin:agent_harness")
            elif pinned and pinned.engine:
                hard = pinned if pinned.model else None
                engine_pin = None if hard else pinned.engine
                why.append(
                    f"Pinned on the agent: {engine_label(pinned.engine)}"
                    + (f" · {pinned.model}" if pinned.model else "")
                )
                rules.append("pin:agent")
        elif agent_mode == "local":
            allowed, strict = set(LOCAL_ENGINES), True
            pinned = _parse_pin((request.agent_policy or {}).get("pinned_model"), agent_harness)
            if agent_harness and agent_harness in LOCAL_ENGINES:
                if pinned and pinned.model:
                    hard = Target(agent_harness, pinned.model)
                else:
                    engine_pin = agent_harness
                rules.append("pin:agent_harness")
            elif pinned and pinned.engine in LOCAL_ENGINES:
                hard = pinned if pinned.model else None
                engine_pin = None if hard else pinned.engine
            why.append("The agent runs on local models only")
            rules.append("pin:agent_local")
            if c.sensitive or (floor and rank(floor) > rank(c.tier)):
                # LOCAL IS THE OPERATOR'S EXPLICIT CHOICE: the minimum (sensitive work ≥
                # Frontier, a floor) applies WITHIN the allowed sources — local runs it.
                why.append("Sensitive work stays local by this agent's policy" if c.sensitive
                           else f"{TIER_LABELS[floor]} work stays local by this agent's policy")
                rules.append("local_by_policy")
        if hard is None and engine_pin is None and allowed is None and agent_mode != "pinned":
            pin = snapshot.job_pins.get(job)
            setup_pin, setup_label = request.job_pin, request.job_pin_label
            if escalation is not None and request.hard_pin is not None:
                setup_pin, setup_label = request.hard_pin, request.hard_pin_label
            if setup_pin is not None and setup_pin.engine:
                if setup_pin.model:
                    hard = setup_pin
                else:
                    engine_pin = setup_pin.engine
                why.append(f"Pinned in Setup: {setup_label}")
                rules.append("pin:setup_job")
            elif pin and pin[0]:
                label = engine_label(pin[0]) + (f" · {pin[1]}" if pin[1] else "")
                if job in policy.hard_pins:
                    hard_is_job = True
                    if pin[1]:
                        hard = Target(pin[0], pin[1])
                    else:
                        engine_pin = pin[0]
                    why.append(f"Job pin (always): {job.capitalize()} → {label}")
                    rules.append("pin:job_hard")
                elif preferred is None:
                    preferred = Target(pin[0], pin[1])
                    why.append(f"Job preference: {job.capitalize()} → {label}")
                    rules.append("prefer:job")
        if preferred is not None and "prefer:job" not in rules and "pin:agent_local" not in rules:
            rules.append("prefer:profile")

        # A floor beats every job pin, hard or soft: the review pinned to haiku under a
        # Frontier floor runs Frontier, and says so.
        if hard is not None and hard_is_job and floor:
            have = model_tier(hard.engine, hard.model)
            if have is not None and rank(have) < rank(floor):
                from .selection import _model_on

                raised = Target(hard.engine, _model_on(policy, hard.engine, tier))
                why.append(f"Floor raised your pin: {hard.model} → {raised.model or 'default'}")
                hard = raised

        # (c) a source for the tier
        fallback = moved = False
        refusal = ""
        retry_after: Optional[float] = None
        local_ok = agent_mode == "local"
        if hard is not None:
            state = snapshot.sources.get(hard.engine)
            target = hard
            if no_metered and state is not None and state.kind in METERED_KINDS:
                target = None
                refusal = (f"Budget spent: this work is pinned to {engine_label(hard.engine)}"
                           f" · {hard.model}, which is metered, and there is no new metered "
                           "spend while the budget is red. Raise the budget or unpin it.")
        else:
            chosen = select(tier, policy, snapshot.sources, allowed=allowed,
                            engine_pin=engine_pin, preferred=preferred,
                            no_metered=no_metered, strict=strict, local_ok=local_ok)
            if chosen.target is None and no_metered:
                # BUDGET RED: no new metered spend. An included source's lower tier, down to
                # the floor, before a refusal (Decision 16).
                for lower in (t for t in reversed(TIERS[:rank(tier)])
                              if rank(t) >= rank(floor or "fast")):
                    retry = select(lower, policy, snapshot.sources, allowed=allowed,
                                   no_metered=True, strict=strict, local_ok=local_ok)
                    if retry.target is not None:
                        chosen.notes.append(f"Budget spent: {TIER_LABELS[lower]} on an "
                                            "included source instead")
                        retry.notes[:0] = chosen.notes
                        chosen, tier = retry, lower
                        break
            why.extend(chosen.notes)
            if chosen.moved_by_headroom:
                rules.append("headroom")
            if chosen.fallback:
                rules.append("fallback")
            if chosen.trial:
                rules.append("half_open")
            fallback, moved = chosen.fallback, chosen.moved_by_headroom
            target, state = chosen.target, chosen.source
            refusal = chosen.refusal
            retry_after = chosen.retry_after_s
        if target is None:
            refusal = refusal or "Nothing connected can take this work."
            why.append(refusal)
            return RouteDecision(
                id=_new_id(), mode="smart", kind=request.kind, step=request.step, tier=tier,
                engine="", model=None, reason=refusal, why=tuple(why), classified_tier=c.tier,
                classification=c, rules=tuple(rules) + ("refused",), role=request.role,
                unit_id=request.unit_id,
                project_id=request.project_id or snapshot.project_id, fallback=True,
                refused=True, refusal=refusal, retry_after_s=retry_after)
        # THE RECORD NEVER DISAGREES WITH THE MODEL: whatever chose it (a pin, a session, a
        # preference, a stand-in), the route is recorded at the model's own tier when known.
        tier = tier_of(policy, target.engine, target.model, tier) or tier
        # BOSSAPP-781: shadow-evaluate Fast tier on mechanical stages (standards, plan, check_tests)
        # without acting on it, so projected savings can be measured before promoting.
        fast_shadow: Optional[ShadowDecision] = None
        if (policy.fast_stage_shadow and request.step in FAST_SHADOW_STAGES
                and tier != FAST and not c.sensitive):
            fast_pick = select(FAST, policy, snapshot.sources, allowed=allowed,
                               no_metered=no_metered, strict=strict, local_ok=local_ok)
            if fast_pick.target is not None:
                fast_shadow = ShadowDecision(
                    tier=FAST, engine=fast_pick.target.engine, model=fast_pick.target.model,
                    reason=f"Shadow Fast candidate for mechanical stage ({request.step})",
                    classified_tier=c.tier, classifier=c.classifier, confidence=c.confidence,
                    rules=("fast_stage_shadow",),
                )
        picked = f"{TIER_LABELS[tier]} · {engine_label(target.engine)}" + (
            f" · {target.model}" if target.model else "")
        reason = picked + " — " + _headline(why, c)
        return RouteDecision(
            id=_new_id(), mode="smart", kind=request.kind, step=request.step, tier=tier,
            engine=target.engine, model=target.model, reason=reason, why=tuple(why),
            classified_tier=c.tier, classification=c, rules=tuple(rules),
            source_id=state.source_id if state else None,
            source_kind=state.kind if state else "",
            escalation=escalation.describe() if escalation else None,
            escalation_signal=escalation.signal if escalation else None,
            role=request.role, unit_id=request.unit_id,
            project_id=request.project_id or snapshot.project_id, fallback=fallback,
            moved_by_headroom=moved, budget_lite=budget_lite,
            headroom=state.headroom.to_dict() if state else None,
            effort=effort, escalation_strategy=escalation_strategy,
            cache_loss_usd_micros=cache_loss_usd_micros,
            shadow=fast_shadow)

    def _remember(self, decision: RouteDecision) -> RouteDecision:
        """The same answer for the same unit and step keeps its route id: one record per
        distinct decision, however often a pipeline asks (arbitration re-routes review_code)."""
        key = (decision.unit_id or "", decision.kind, f"{decision.step}|{decision.ref or ''}")
        with self._lock:
            prior = self._memo.get(key)
            if prior is not None and decision.unit_id and (
                    prior.engine, prior.model, prior.tier, prior.mode) == (
                    decision.engine, decision.model, decision.tier, decision.mode):
                return _with(decision, id=prior.id)
            if decision.unit_id:
                self._memo[key] = decision
                if len(self._memo) > 20_000:
                    self._memo.pop(next(iter(self._memo)))
        return decision


def _agent_mode(request: RouteRequest) -> str:
    return str((request.agent_policy or {}).get("selection_mode") or "router").lower()


def _agent_harness(request: RouteRequest) -> Optional[str]:
    """Pinned engine/harness on an Agent Studio role policy (BOSSAPP-938)."""
    policy = request.agent_policy or {}
    raw = str(policy.get("pinned_harness") or policy.get("pinned_engine") or "").strip().lower()
    return raw or None


def _blocked(target: Target, snapshot: Snapshot, *, no_metered: bool = False) -> Optional[str]:
    """Why a pinned session's source can't run now (exhausted, limited, failing, metered while
    the budget is red), or None."""
    from .selection import _why_not

    return _why_not(target, snapshot.sources.get(target.engine), None, no_metered=no_metered)


def _headline(why: list[str], c: Classification) -> str:
    for line in reversed(why):
        if line.startswith(("Escalated", "Floor", "Budget", "Pinned", "Job pin", "Job pref",
                            "The session", "Waiting", "No ")) or any(
                word in line for word in ("moves to", "exhausted", "failing", "limit hit",
                                          "stands in")):
            return line
    return c.reason


def _new_id() -> str:
    return f"route_{uuid.uuid4().hex[:16]}"


def _with(decision: RouteDecision, **changes: Any) -> RouteDecision:
    from dataclasses import replace

    return replace(decision, **changes)


ROUTER = Router()


def headroom_of(snapshot: Snapshot, engine: str) -> Optional[Headroom]:
    state = snapshot.sources.get(engine)
    return state.headroom if state else None
