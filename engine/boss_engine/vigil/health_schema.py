"""The health model's schema checks, importable without numpy (S5: the health-skill import and
validate routes are configuration code that runs in the API; ``vigil.health`` computes scores
and re-exports these names)."""
from __future__ import annotations

from typing import Any, Mapping

COMPONENTS = ("availability", "latency", "errors", "saturation", "anomaly")


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _kind(v: Any) -> str:
    return {list: "a list", tuple: "a list", str: "text", bool: "true/false", int: "a number",
            float: "a number", type(None): "empty"}.get(type(v), "an object"
                                                         if isinstance(v, Mapping) else
                                                         type(v).__name__)


def validate_skill(skill: Any) -> list[str]:
    """Problems with a health-skill definition (empty when it is usable).

    TOTAL (#549 re-test P-2): any shape at all — a list where an object belongs, a number where
    a list belongs, nesting of the wrong kind — gets a problem naming the field and the shape it
    needs, never an exception. An agent's draft is untrusted input."""
    try:
        return _validate_skill(skill)
    except Exception as error:  # noqa: BLE001 — the last guard: a refusal, never a crash
        return [f"the health model could not be read ({type(error).__name__}); check every "
                "field has the shape the health_model schema gives it"]


def _validate_skill(skill: Any) -> list[str]:
    p: list[str] = []
    if not isinstance(skill, Mapping):
        return [f"skill: must be an object, not {_kind(skill)}"]
    if not skill.get("name"):
        p.append("name: required")
    svc = skill.get("services", "*")
    if svc != "*" and not (isinstance(svc, (list, tuple)) and all(isinstance(s, str) for s in svc)):
        p.append("services: a list of service names, or \"*\"")
    t = skill.get("targets") or {}
    if not isinstance(t, Mapping):
        p.append(f"targets: an object (availability, error_slo, latency_share, latency), not "
                 f"{_kind(t)}")
        t = {}
    for k in ("availability", "error_slo", "latency_share"):
        if k in t and not (_num(t[k]) and 0.5 <= t[k] < 1):
            p.append(f"targets.{k}: a fraction in [0.5, 1)")
    if "latency" in t:
        if not isinstance(t["latency"], Mapping):
            p.append(f"targets.latency: an object, signal -> target, not {_kind(t['latency'])}")
        else:
            for sig, v in t["latency"].items():
                if not isinstance(sig, str) or not _num(v) or not v > 0:
                    p.append(f"targets.latency.{sig}: a positive number")
    w = skill.get("weights") or {}
    if not isinstance(w, Mapping):
        p.append(f"weights: an object, component -> weight ({', '.join(COMPONENTS)}), not "
                 f"{_kind(w)}")
        w = {}
    for k, v in w.items():
        if k not in COMPONENTS:
            p.append(f"weights.{k}: unknown component ({', '.join(COMPONENTS)})")
        elif not _num(v) or v < 0:
            p.append(f"weights.{k}: a non-negative number")
    if w and all(_num(v) for v in w.values()) and sum(float(v) for v in w.values()) <= 0:
        p.append("weights: at least one weight must be above zero")
    ex = skill.get("exclude_signals")
    if ex is not None and not (isinstance(ex, (list, tuple))
                               and all(isinstance(x, str) for x in ex)):
        p.append("exclude_signals: a list of signal names")
    g = skill.get("grades")
    if g is not None:
        ok = isinstance(g, Mapping) and all(_num(g.get(k)) for k in ("healthy", "watch",
                                                                       "at_risk"))
        if not ok or not 100 >= g["healthy"] > g["watch"] > g["at_risk"] > 0:
            p.append("grades: {healthy, watch, at_risk}, healthy > watch > at_risk, all in "
                     "(0, 100]")
    if "availability_cap" in skill and not (_num(skill["availability_cap"])
                                            and 0 <= skill["availability_cap"] <= 100):
        p.append("availability_cap: 0-100")
    slis = skill.get("slis") or {}
    if not isinstance(slis, Mapping):
        p.append(f"slis: an object, component -> {{signal, source?}} (components: "
                 f"{', '.join(COMPONENTS[:4])}), not {_kind(slis)}; e.g. slis: {{availability: "
                 "{signal: http_success_ratio}, latency: {signal: p95_latency_ms}}")
        slis = {}
    for comp, d in slis.items():
        if comp not in COMPONENTS[:4]:
            p.append(f"slis.{comp}: unknown component ({', '.join(COMPONENTS[:4])})")
        elif not isinstance(d, Mapping) or not isinstance(d.get("signal"), str) \
                or not d.get("signal"):
            p.append(f"slis.{comp}: needs a signal name (text)")
        elif comp == "availability" and d.get("source", "request") not in ("request", "probe",
                                                                           "time"):
            p.append("slis.availability.source: request, probe or time")
    ticket_cfg = (skill.get("investigate") or {}).get("tickets") or {}
    if "require_region" in ticket_cfg and not isinstance(ticket_cfg["require_region"], bool):
        p.append("investigate.tickets.require_region must be true or false")
    cfg = ticket_cfg.get("jira_mcp")
    rules = ticket_cfg.get("alarm_checks")
    if rules is not None:
        from . import incident_metrics
        try:
            incident_metrics.validate(rules)
        except ValueError as exc:
            p.append(str(exc))
    if cfg is not None:
        from .incident_evidence import validate
        try:
            validate(cfg)
        except ValueError as exc:
            p.append(str(exc))
    return p
