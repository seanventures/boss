"""Operation Vigil's agents on the scripted conformance engine (``services.scripted_engine``).

Tests and the conformance gate run Vigil's validator, root-cause and skill-author agents on the
engine ``scripted``: BOSS's whole agent path runs (role, grants, the engine pin, the route, the
budget reservation and settlement, the ledger row, the agent run record, the answer parsing),
and this module plays the model's part deterministically from the facts the agent was given.
It is never a product fallback: the scripted engine runs only under ``BOSS_SCRIPTED_ENGINE=1``.

Each ask carries its facts as ``vigil_<name>: <json>`` lines (``vigil.agents.run_agent``).
"""
from __future__ import annotations

import json
import re
from typing import Any

_FACT = re.compile(r"^\s*vigil_(\w+): (.*)$", re.M)


def facts_of(prompt: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for m in _FACT.finditer(prompt or ""):
        try:
            out[m.group(1)] = json.loads(m.group(2))
        except ValueError:
            out[m.group(1)] = m.group(2)
    return out


def reply(prompt: str) -> str:
    text = prompt or ""
    facts = facts_of(text)
    if "OPERATION VIGIL VALIDATOR" in text:
        body = _validator(facts)
    elif "OPERATION VIGIL ROOT CAUSE" in text:
        body = _root_cause(facts)
    elif "OPERATION VIGIL SKILL AUTHOR" in text:
        body = _skill_author(facts)
    else:
        body = {"outcome": "failed", "reason": "scripted: not a Vigil ask this engine plays"}
    return "Scripted Vigil agent.\n" + json.dumps(body, sort_keys=True)


def _validator(facts: dict[str, Any]) -> dict[str, Any]:
    checks = list((facts.get("checks") or []))
    by = {c.get("check"): c for c in checks if isinstance(c, dict)}
    ch = by.get("changes") or {}
    if ch.get("result") == "disagree":
        return {"outcome": "completed", "verdict": "rejected",
                "reason": f"expected: {ch.get('detail', '')}"[:200]}
    ran = [c for c in checks if isinstance(c, dict) and c.get("result") in ("agree", "disagree")
           and c.get("check") != "peers"]
    agree = sum(1 for c in ran if c["result"] == "agree")
    disagree = sum(1 for c in ran if c["result"] == "disagree")
    if agree > disagree:
        lost = [c["check"] for c in ran if c["result"] == "disagree"]
        return {"outcome": "completed", "verdict": "confirmed",
                "reason": f"{agree} of {len(ran)} checks hold; {', '.join(lost)} alone does not "
                          "outweigh them"}
    if disagree > agree:
        return {"outcome": "completed", "verdict": "rejected",
                "reason": f"{disagree} of {len(ran)} checks do not hold"}
    return {"outcome": "completed", "verdict": "inconclusive",
            "reason": "the checks split evenly; the evidence does not decide it"}


def _root_cause(facts: dict[str, Any]) -> dict[str, Any]:
    problem = facts.get("problem") or {}
    changes = [c for c in facts.get("changes") or [] if isinstance(c, dict)
               and c.get("kind") != "maintenance"]
    hyps = [h for h in facts.get("hypotheses") or [] if isinstance(h, dict)]
    logs = (facts.get("logs") or {}).get("templates") or []
    origin = problem.get("origin") or {}
    svc = (problem.get("services") or [None])[0] or origin.get("service") or "the service"
    evidence = [{"kind": "report", "ref": f"#p-{problem.get('id')}",
                 "title": problem.get("title") or "the problem"}]
    if changes:
        c = changes[0]
        cause = f"{str(c.get('kind', 'change')).replace('_', ' ')} {c.get('title') or c.get('ref')}"
        confidence, fix = 0.7, f"Roll back or fix {c.get('title') or c.get('ref')}"
        evidence.append({"kind": "change", "ref": str(c.get("ref") or ""),
                         "title": str(c.get("title") or "")})
    elif logs:
        t = logs[0]
        cause = f"{svc} started logging '{str(t.get('template'))[:80]}'"
        confidence, fix = 0.5, f"Find what makes {svc} log this and fix it"
        evidence.append({"kind": "log_template", "ref": "", "title": str(t.get("template"))[:120]})
    elif hyps and hyps[0].get("root_cause"):
        cause, confidence = str(hyps[0]["root_cause"]), 0.4
        fix = f"Check {hyps[0].get('cause_key') or svc}"
    else:
        cause, confidence, fix = f"unknown fault in {svc}", 0.2, f"Investigate {svc} by hand"
    for t in (facts.get("tickets") or [])[:3]:
        if isinstance(t, dict):
            evidence.append({"kind": "ticket", "ref": str(t.get("key") or ""),
                             "title": str(t.get("title") or "")})
    tickets = len(facts.get("tickets") or [])
    return {
        "outcome": "completed", "reason": "scripted root cause",
        "cause": cause,
        "first_failure": (f"{origin.get('signal') or (problem.get('signals') or ['a signal'])[0]} "
                          f"on {svc} in {origin.get('region') or (problem.get('regions') or ['?'])[0]}"
                          f" at {problem.get('start')}"),
        "impact": (f"{len(problem.get('regions') or [])} region(s) affected"
                   + (f"; {tickets} customer ticket(s)" if tickets else "")),
        "confidence": confidence, "suggested_fix": fix, "evidence": evidence,
    }


def _skill_author(facts: dict[str, Any]) -> dict[str, Any]:
    """A health skill drafted from the signals the agent was shown."""
    signals = [s for s in facts.get("signals") or [] if isinstance(s, dict)]
    services = sorted({str(s) for s in facts.get("services") or []}) or ["*"]
    by_kind: dict[str, str] = {}
    for s in signals:
        by_kind.setdefault(str(s.get("kind") or "other"), str(s.get("id")))
    name = str(facts.get("name") or "drafted-health-model")
    lines = ["kind: health_model", "schema: vigil.health_model/v1", f"name: {name}",
             "services:"] + [f"  - {s}" for s in services]
    slis = []
    for comp, kinds in (("availability", ("availability",)), ("latency", ("latency",)),
                        ("errors", ("errors",))):
        sig = next((by_kind[k] for k in kinds if k in by_kind), None)
        if sig:
            slis.append(f"  {comp}:\n    signal: {sig}")
    if slis:
        lines += ["slis:"] + slis
    lines += ["targets:", "  availability: 0.995", "weights:", "  availability: 0.5",
              "  latency: 0.2", "  errors: 0.15", "  saturation: 0.1", "  anomaly: 0.05",
              "outage:", "  rule: errors above 1% for 5 minutes"]
    return {"outcome": "completed", "reason": "scripted draft",
            "skill_yaml": "\n".join(lines) + "\n",
            "notes": f"{len(slis)} SLI(s) from {len(signals)} signal(s)"}
