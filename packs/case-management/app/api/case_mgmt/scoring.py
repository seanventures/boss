"""Deterministic, explainable alert scoring (SPEC §3.4, control CM-03, AT-04).

    risk_score = clamp(0..100, Σ weight_c × points_c)

Every component is 0..100 points; the weights (`rules.scoring_weights`) sum to 1. The result
keeps its breakdown (component -> input, points, weight, contribution) so the alert shows why
it scored what it did. No model, no randomness: the same alert always scores the same.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional

from .config import PackConfig


def _amount_points(amount: Decimal, tiers: list) -> int:
    for bound, points in tiers:
        if bound is None or amount < Decimal(str(bound)):
            return int(points)
    return int(tiers[-1][1])


def _history_points(prior: int, tiers: list) -> int:
    best = 0
    for at_least, points in tiers:
        if prior >= int(at_least):
            best = int(points)
    return best


def band_for(score: int, bands: dict[str, Any]) -> str:
    if score < bands["low"]:
        return "low"
    if score < bands["medium"]:
        return "medium"
    if score < bands["high"]:
        return "high"
    return "critical"


def score(config: PackConfig, *, raw_score: Optional[float], typology_ids: list[str],
          kyc_rating: Optional[str], amount: Decimal, prior_alerts: int,
          pep_status: Optional[str]) -> dict[str, Any]:
    """{risk_score, risk_band, breakdown}."""
    weights = config.get("rules", "scoring_weights")
    points = config.get("rules", "scoring_points")
    typ = points["typology"]
    typ_points = max((typ.get(t, typ.get("default", 50)) for t in typology_ids),
                     default=typ.get("default", 50))
    parts = {
        "source": (raw_score, max(0.0, min(100.0, float(raw_score))) if raw_score is not None
                   else 0.0),
        "typology": (typology_ids, float(typ_points)),
        "kyc": (kyc_rating or "unknown",
                float(points["kyc"].get(kyc_rating or "unknown", points["kyc"]["unknown"]))),
        "amount": (str(amount), float(_amount_points(Decimal(str(amount)), points["amount"]))),
        "history": (prior_alerts, float(_history_points(prior_alerts, points["history"]))),
        "pep": (pep_status or "none", float(points["pep"].get(pep_status or "none", 0))),
    }
    breakdown = {}
    total = Decimal("0")
    for name, (value, pts) in parts.items():
        w = Decimal(str(weights.get(name, 0)))
        contribution = (w * Decimal(str(pts))).quantize(Decimal("0.01"))
        total += contribution
        breakdown[name] = {"input": value, "points": pts, "weight": float(w),
                           "contribution": float(contribution)}
    value = int(max(Decimal(0), min(Decimal(100), total)).quantize(Decimal(1),
                                                                    rounding=ROUND_HALF_UP))
    band = band_for(value, config.get("rules", "scoring_bands"))
    return {"risk_score": value, "risk_band": band,
            "breakdown": {"components": breakdown, "total": float(total),
                          "bands": dict(config.get("rules", "scoring_bands"))}}


__all__ = ["band_for", "score"]
