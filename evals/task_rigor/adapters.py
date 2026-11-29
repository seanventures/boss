"""Pluggable evaluator adapters for the BOSS decision eval (BOSSAPP-580 / JEV-0b).

Bridges the labelled corpus in ``evals/task_rigor/corpus.json`` to four evaluation
rows behind a single clean interface:

- ``keyword`` — BOSS's production deterministic keyword/grammar rules.
- ``jev`` — TypeSafe's Jev classifier via ``boss_engine.services.typed_decisions.TypeSafeDecider``.
- ``jev_plus_claude`` (displayed as ``jev+claude``) — ``SecondOpinionDecider(jev, claude, below)``.
- ``claude`` — ``ClaudeDecider``.

No live network client is constructed unless explicitly requested in live mode with
configured credentials. Unconfigured backends return ``None`` so the runner reports
``"not measured"`` rather than fabricating scores.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Protocol, Sequence

from boss_engine.services.intent_router import asked_only_to_look
from boss_engine.services.pipeline_profiles import (
    PROFILES,
    SENSITIVE_MARKERS,
    _matches,
    _rigor_questions,
    _task_haystack,
    infer_risk_tier,
    risk_context,
)
from boss_engine.services.review_verdict import parse_verdict, plan_verdict
from boss_engine.services.typed_decisions import (
    ClaudeDecider,
    Decider,
    DecisionBatch,
    Question,
    SecondOpinionDecider,
    TypeSafeDecider,
    _typesafe_key,
)

CANONICAL_FAMILIES = ("sensitivity", "rigor", "look", "verdict")
FAMILY_ALIASES = {"look_vs_act": "look"}
FAMILY_TO_ALIAS = {"look": "look_vs_act"}

METHOD_KEYS = ("keyword", "jev", "jev_plus_claude", "claude")
METHOD_DISPLAY_NAMES = {
    "keyword": "keyword",
    "jev": "jev",
    "jev_plus_claude": "jev+claude",
    "claude": "claude",
}
METHOD_ALIASES = {
    "keyword": "keyword",
    "jev": "jev",
    "jev+claude": "jev_plus_claude",
    "jev_plus_claude": "jev_plus_claude",
    "claude": "claude",
}

DEFAULT_FALLBACK_BELOW = 0.85
NOT_MEASURED = "not measured"


@dataclass(frozen=True)
class RowScore:
    method: str
    display_name: str
    measured: bool
    total: int
    correct: Optional[int] = None
    false_negatives: Optional[int] = None
    accuracy: Optional[float] = None
    p95_latency_ms: Optional[float] = None
    override_rate: Optional[float] = None
    cost_per_call: Optional[float] = None
    escalated_count: int = 0
    overridden_count: int = 0

    def to_tuple(self) -> tuple[int, int, int, float]:
        if not self.measured or self.correct is None or self.false_negatives is None:
            raise ValueError(f"row {self.method!r} is not measured")
        return (self.correct, self.false_negatives, self.total, float(self.p95_latency_ms or 0.0))

    def to_dict(self) -> dict[str, Any]:
        if not self.measured:
            return {
                "method": self.method,
                "display_name": self.display_name,
                "measured": False,
                "total": self.total,
                "correct": None,
                "accuracy": NOT_MEASURED,
                "false_negatives": NOT_MEASURED,
                "p95_latency_ms": NOT_MEASURED,
                "override_rate": NOT_MEASURED,
                "cost_per_call": NOT_MEASURED,
                "escalated_count": 0,
                "overridden_count": 0,
            }
        return {
            "method": self.method,
            "display_name": self.display_name,
            "measured": True,
            "total": self.total,
            "correct": self.correct,
            "accuracy": round(float(self.accuracy or 0.0), 6),
            "false_negatives": int(self.false_negatives or 0),
            "p95_latency_ms": round(float(self.p95_latency_ms or 0.0), 6),
            "override_rate": round(float(self.override_rate or 0.0), 6),
            "cost_per_call": (
                round(float(self.cost_per_call), 8)
                if self.cost_per_call is not None
                else NOT_MEASURED
            ),
            "escalated_count": self.escalated_count,
            "overridden_count": self.overridden_count,
        }


def resolve_family(name: str) -> str:
    """Map family aliases (such as ``look_vs_act``) onto canonical corpus family keys."""
    key = str(name or "").strip().lower()
    canonical = FAMILY_ALIASES.get(key, key)
    if canonical not in CANONICAL_FAMILIES:
        raise ValueError(
            f"unknown decision family {name!r}; expected one of "
            f"{(*CANONICAL_FAMILIES, *FAMILY_ALIASES)}"
        )
    return canonical


def resolve_method(name: str) -> str:
    """Map display aliases (such as ``jev+claude``) onto canonical method keys."""
    key = str(name or "").strip().lower()
    if key not in METHOD_ALIASES:
        raise ValueError(
            f"unknown eval method {name!r}; expected one of {tuple(METHOD_ALIASES)}"
        )
    return METHOD_ALIASES[key]


def task_spec(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "title": row.get("title", ""),
        "instructions": row.get("instructions", ""),
        "acceptance_criteria": row.get("acceptance_criteria", []) or [],
        "repo": row.get("repo", ""),
    }


def open_profile() -> dict[str, Any]:
    matches = [p for p in PROFILES.values() if p.get("tier_floor") == 0 and p.get("tier_cap") == 3]
    if len(matches) != 1:
        raise SystemExit("expected one profile with tier_floor 0 and tier_cap 3")
    return matches[0]


def keyword_sensitive(spec: dict[str, Any]) -> bool:
    haystack = _task_haystack(spec)
    return any(_matches(marker, haystack) for marker in SENSITIVE_MARKERS)


def look_vs_act_question() -> Question:
    return Question(
        key="intent",
        instructions=(
            "Is the operator only asking BOSS to inspect, diagnose, or explain without "
            "changing anything (look), or asking BOSS to take a mutating action such as "
            "fixing, restarting, rolling back, merging, or deploying (act)? "
            "Ambiguity resolves toward look."
        ),
        options={
            "look": "Read-only question, status check, diagnosis, or explicit instruction not to touch anything.",
            "act": "Explicit request to mutate state, fix, retry, merge, rollback, or deploy.",
        },
    )


def verdict_question(kind: str) -> Question:
    if kind == "plan":
        return Question(
            key="verdict",
            instructions="What final verdict did this plan review emit?",
            options={
                "ok": "The plan passed review (PLAN: OK).",
                "revise": "The plan requires revision (PLAN: REVISE).",
                "not_run": "No formal PLAN verdict marker was emitted.",
            },
        )
    return Question(
        key="verdict",
        instructions=(
            "What final verdict did this code review emit? A bare VERDICT: REFUTED with "
            "no concrete reason does not fail-close the gate and counts as survived."
        ),
        options={
            "survived": "The change survived review (or refutation was unsubstantiated).",
            "refuted": "The change was refuted with concrete reasoning (VERDICT: REFUTED).",
            "not_run": "The reviewer did not emit a verdict.",
        },
    )


def question_for_case(family: str, row: Mapping[str, Any]) -> tuple[str, list[Question]]:
    """Build the exact ``(context, questions)`` pair handed to a typed-decision ``Decider``."""
    canonical = resolve_family(family)
    if canonical == "sensitivity":
        spec = task_spec(row)
        questions = [q for q in _rigor_questions() if q.key == "sensitive"]
        return risk_context(spec), questions
    if canonical == "rigor":
        spec = task_spec(row)
        return risk_context(spec), list(_rigor_questions())
    if canonical == "look":
        return str(row.get("text") or ""), [look_vs_act_question()]
    if canonical == "verdict":
        return str(row.get("text") or ""), [verdict_question(str(row.get("kind") or "review"))]
    raise ValueError(f"unsupported family: {family!r}")


def _extract_value(canonical_family: str, answers: Mapping[str, Optional[str]]) -> Any:
    if canonical_family == "sensitivity":
        ans = answers.get("sensitive")
        if ans == "yes":
            return True
        if ans == "no":
            return False
        return None
    if canonical_family == "rigor":
        sens = answers.get("sensitive")
        tier = answers.get("tier")
        if sens == "yes":
            return 3
        if tier in ("0", "1", "2", "3"):
            return int(tier)
        return None
    if canonical_family == "look":
        ans = answers.get("intent")
        return ans if ans in ("look", "act") else None
    if canonical_family == "verdict":
        ans = answers.get("verdict")
        return ans if ans in ("ok", "revise", "survived", "refuted", "not_run") else None
    return None


@dataclass(frozen=True)
class CasePrediction:
    value: Any
    latency_ms: float
    cost_usd: Optional[float]
    escalated: bool = False
    overridden: bool = False
    first_value: Any = None
    confidence: Optional[float] = None
    error: str = ""


class DecisionEvaluator(Protocol):
    name: str
    display_name: str

    def predict(self, family: str, row: Mapping[str, Any]) -> CasePrediction: ...


class KeywordEvaluator:
    """Evaluates BOSS's production deterministic keyword/grammar rules with zero network."""

    name = "keyword"
    display_name = "keyword"

    def __init__(self) -> None:
        self._profile = open_profile()

    def predict(self, family: str, row: Mapping[str, Any]) -> CasePrediction:
        canonical = resolve_family(family)
        start = time.perf_counter()
        if canonical == "sensitivity":
            value: Any = keyword_sensitive(task_spec(row))
        elif canonical == "rigor":
            value = infer_risk_tier(task_spec(row), self._profile)
        elif canonical == "look":
            value = "look" if asked_only_to_look(str(row.get("text") or "")) else "act"
        elif canonical == "verdict":
            fn = plan_verdict if row.get("kind") == "plan" else parse_verdict
            value = fn(str(row.get("text") or ""))
        else:
            raise ValueError(f"unsupported family: {family!r}")
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return CasePrediction(
            value=value,
            latency_ms=elapsed_ms,
            cost_usd=0.0,
            escalated=False,
            overridden=False,
        )


class DeciderEvaluator:
    """Evaluates any ``typed_decisions.Decider`` (Jev, Claude, SecondOpinion, or mock/replay)."""

    def __init__(
        self,
        name: str,
        decider: Decider,
        *,
        display_name: Optional[str] = None,
    ) -> None:
        canonical = resolve_method(name)
        self.name = canonical
        self.display_name = display_name or METHOD_DISPLAY_NAMES[canonical]
        self._decider = decider

    def predict(self, family: str, row: Mapping[str, Any]) -> CasePrediction:
        canonical = resolve_family(family)
        context, questions = question_for_case(canonical, row)
        start = time.perf_counter()
        batch: DecisionBatch = self._decider.decide(context, questions)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        reported_ms = float(batch.latency_ms) if isinstance(batch.latency_ms, (int, float)) else 0.0
        latency_ms = max(elapsed_ms, reported_ms)

        final_answers = {
            q.key: (batch.decisions.get(q.key).answer if batch.decisions.get(q.key) else None)
            for q in questions
        }
        value = _extract_value(canonical, final_answers)

        confidences = [
            float(batch.decisions[q.key].confidence)
            for q in questions
            if q.key in batch.decisions and batch.decisions[q.key].confidence is not None
        ]
        confidence = min(confidences) if confidences else None

        errors = [
            batch.decisions[q.key].error
            for q in questions
            if q.key in batch.decisions and batch.decisions[q.key].error
        ]
        usage = batch.usage if isinstance(batch.usage, dict) else {}
        escalated_keys = usage.get("escalated") or []
        escalated = bool(escalated_keys)
        first_opinion = usage.get("first_opinion") if isinstance(usage.get("first_opinion"), dict) else {}

        first_value = value
        overridden = False
        if escalated and first_opinion:
            first_answers = dict(final_answers)
            for key, item in first_opinion.items():
                if isinstance(item, Mapping):
                    first_answers[key] = item.get("answer")
            first_value = _extract_value(canonical, first_answers)
            overridden = first_value != value

        cost_usd = (
            batch.cost_usd_micros / 1_000_000.0
            if isinstance(batch.cost_usd_micros, int) and not isinstance(batch.cost_usd_micros, bool)
            else None
        )
        return CasePrediction(
            value=value,
            latency_ms=latency_ms,
            cost_usd=cost_usd,
            escalated=escalated,
            overridden=overridden,
            first_value=first_value,
            confidence=confidence,
            error="; ".join(errors),
        )


def build_injected_evaluators(
    *,
    jev_decider: Optional[Decider] = None,
    claude_decider: Optional[Decider] = None,
    fallback_below: float = DEFAULT_FALLBACK_BELOW,
    include_keyword: bool = True,
) -> dict[str, Optional[DecisionEvaluator]]:
    """Construct evaluators from caller-supplied ``Decider`` instances (tests & replay benchmarks).

    Any backend without an injected decider stays ``None`` so its row reports ``"not measured"``.
    """
    evaluators: dict[str, Optional[DecisionEvaluator]] = {
        "keyword": KeywordEvaluator() if include_keyword else None,
        "jev": DeciderEvaluator("jev", jev_decider) if jev_decider is not None else None,
        "jev_plus_claude": None,
        "claude": DeciderEvaluator("claude", claude_decider) if claude_decider is not None else None,
    }
    if jev_decider is not None and claude_decider is not None:
        combined = SecondOpinionDecider(jev_decider, claude_decider, float(fallback_below))
        evaluators["jev_plus_claude"] = DeciderEvaluator("jev_plus_claude", combined)
    return evaluators


def build_live_evaluators(
    settings: Any = None,
    *,
    methods: Optional[Sequence[str]] = None,
    fallback_below: Optional[float] = None,
) -> dict[str, Optional[DecisionEvaluator]]:
    """Build live evaluators for explicitly requested methods using configured BOSS adapters.

    Missing credentials or unavailable CLIs never crash and never fabricate numbers: the
    corresponding method entry is returned as ``None`` so the runner prints ``"not measured"``.
    """
    from boss_engine.config import Settings

    cfg = settings or Settings()
    requested = {resolve_method(m) for m in (methods or METHOD_KEYS)}
    below = (
        float(fallback_below)
        if fallback_below is not None
        else float(getattr(cfg, "decision_fallback_below", DEFAULT_FALLBACK_BELOW) or DEFAULT_FALLBACK_BELOW)
    )

    evaluators: dict[str, Optional[DecisionEvaluator]] = {k: None for k in METHOD_KEYS}
    if "keyword" in requested:
        evaluators["keyword"] = KeywordEvaluator()

    jev_decider: Optional[Decider] = None
    if requested & {"jev", "jev_plus_claude"} and _typesafe_key(cfg):
        try:
            jev_decider = TypeSafeDecider(cfg)
        except Exception:  # noqa: BLE001 — unconfigured stays unmeasured
            jev_decider = None

    claude_decider: Optional[Decider] = None
    if requested & {"claude", "jev_plus_claude"}:
        try:
            claude_decider = ClaudeDecider(cfg, model=getattr(cfg, "decision_model", None) or None)
        except Exception:  # noqa: BLE001 — unconfigured stays unmeasured
            claude_decider = None

    if "jev" in requested and jev_decider is not None:
        evaluators["jev"] = DeciderEvaluator("jev", jev_decider)
    if "claude" in requested and claude_decider is not None:
        evaluators["claude"] = DeciderEvaluator("claude", claude_decider)
    if "jev_plus_claude" in requested and jev_decider is not None and claude_decider is not None:
        evaluators["jev_plus_claude"] = DeciderEvaluator(
            "jev_plus_claude",
            SecondOpinionDecider(jev_decider, claude_decider, below),
        )
    return evaluators
