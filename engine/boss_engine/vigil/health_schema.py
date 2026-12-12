"""The health model's schema checks, importable without numpy (S5: the health-skill import and
validate routes are configuration code that runs in the API; ``vigil.health`` computes scores
and re-exports these names)."""
from __future__ import annotations

from typing import Any, Mapping

COMPONENTS = ("availability", "latency", "errors", "saturation", "anomaly")


def validate_skill(skill: Mapping[str, Any]) -> list[str]:
    """Problems with a health-skill definition (empty when it is usable)."""
    p: list[str] = []
    if not isinstance(skill, Mapping):
        return ["skill: must be an object"]
    if not skill.get("name"):
        p.append("name: required")
    svc = skill.get("services", "*")
    if svc != "*" and not (isinstance(svc, (list, tuple)) and all(isinstance(s, str) for s in svc)):
        p.append("services: a list of service names, or \"*\"")
    t = skill.get("targets") or {}
    for k in ("availability", "error_slo", "latency_share"):
        if k in t and not (isinstance(t[k], (int, float)) and 0.5 <= t[k] < 1):
            p.append(f"targets.{k}: a fraction in [0.5, 1)")
    if "latency" in t:
        if not isinstance(t["latency"], Mapping):
            p.append("targets.latency: signal -> target")
        else:
            for sig, v in t["latency"].items():
                if not isinstance(sig, str) or isinstance(v, bool) or \
                        not isinstance(v, (int, float)) or not v > 0:
                    p.append(f"targets.latency.{sig}: a positive number")
    if not isinstance(t, Mapping):
        p.append("targets: an object")
    w = skill.get("weights") or {}
    for k, v in w.items():
        if k not in COMPONENTS:
            p.append(f"weights.{k}: unknown component ({', '.join(COMPONENTS)})")
        elif isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
            p.append(f"weights.{k}: a non-negative number")
    if w and all(isinstance(v, (int, float)) for v in w.values()) and \
            sum(float(v) for v in w.values()) <= 0:
        p.append("weights: at least one weight must be above zero")
    ex = skill.get("exclude_signals")
    if ex is not None and not (isinstance(ex, (list, tuple))
                               and all(isinstance(x, str) for x in ex)):
        p.append("exclude_signals: a list of signal names")
    g = skill.get("grades")
    if g is not None:
        try:
            if not 100 >= g["healthy"] > g["watch"] > g["at_risk"] > 0:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            p.append("grades: healthy > watch > at_risk, all in (0, 100]")
    if "availability_cap" in skill and not (isinstance(skill["availability_cap"], (int, float))
                                            and 0 <= skill["availability_cap"] <= 100):
        p.append("availability_cap: 0-100")
    for comp, d in (skill.get("slis") or {}).items():
        if comp not in COMPONENTS[:4]:
            p.append(f"slis.{comp}: unknown component")
        elif not isinstance(d, Mapping) or not isinstance(d.get("signal"), str) \
                or not d.get("signal"):
            p.append(f"slis.{comp}: needs a signal name (text)")
        elif comp == "availability" and d.get("source", "request") not in ("request", "probe",
                                                                           "time"):
            p.append("slis.availability.source: request, probe or time")
    return p
