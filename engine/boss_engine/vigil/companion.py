"""The Vigil ops companion for Solution Packs (Phase 5, docs/packs/OPS.md): the loop that
watches an installed pack's app and fixes it through BOSS.

    detect ─► root cause (with evidence) ─► proposed fix ─► governed BOSS code task
      ▲                                                        │ (the normal gates: tests,
      │                                                        ▼  review, a PR a person merges)
    close ◄── verified: the metric recovered ◄── deploy ◄── build passed

Every transition is audited (``pack_ops.incident.<stage>``) and the incident is an ordinary BOSS
incident (``incidents``), so it shows wherever app incidents show.

WHAT IT REUSES, NOT A SECOND ENGINE:

- detection is Vigil's statistical suite (``vigil.detect.suite.detect``) for seasonal anomalies
  (the alert-volume task), plus the pack's SLOs for threshold tasks (error rate, p95) and a
  backlog-vs-clearance projection for SLA breach risk;
- root cause is Vigil's root-cause agent (``vigil.agents.run_agent``, role ``root_cause``, the
  engine and model from Vigil settings) with Vigil's ask (``vigil.rootcause.ASK``) and the
  change feed around the window; the card has Vigil's shape (cause, first failure, impact,
  evidence, confidence, suggested fix). In tests the engine is the scripted conformance engine;
  nothing here is Claude-only or keyword-driven;
- the fix is BOSS's own ``create_code_task`` (the same governed path ``vigil.rootcause.
  create_fix`` uses), the build's state is the one every surface reads (``factory_view``), and
  the deploy is ``deploy_app`` with its deploy policy;
- verification is BOSS's own reading of the metric after the deploy, never the fixing agent's
  word (the principle of ``incident_response.look_at_recovery``).

PORTS. The loop is a pure state machine over ``Ports`` (metrics, changes, investigate, build,
build state, deploy, notify, clock) and a ``Ledger`` (where incidents live and how each stage is
audited). ``for_install`` / ``IncidentLedger`` wire it to BOSS; tests wire the sample pack app
fixture and the scripted engine (engine/tests/packs/test_pack_ops_loop.py, the Phase 5 exit test).

THE DATA RULE. Finding details, the root-cause card, the fix brief and verification windows are
customer data: ``IncidentLedger`` writes them as files on the Vigil store and keeps only ids,
stages, references and checksums in Postgres.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence

from ..packs.ops_schema import duration_s

STEP_S = 300
#: The stages, in order. Terminal: closed (verified), notified (notify-only task),
#: escalated (a person must act: the build failed, no cause was found, or it did not recover).
STAGES = ("detected", "investigated", "fix_proposed", "build_requested", "build_passed",
          "deployed", "verified", "closed")
TERMINAL = frozenset({"closed", "notified", "escalated"})
#: factory_view build states: passed (a person merged, or it is already deployed), still going,
#: and stopped (the gates stopped it).
BUILD_PASSED = frozenset({"merged", "deployed", "done_no_pr"})
BUILD_STOPPED = frozenset({"failed", "cancelled", "blocked", "budget_refused"})
DEFAULT_WINDOW = "1h"
DEFAULT_VERIFY_FOR = "30m"
BASELINE_WEEKS = 3


class CompanionError(RuntimeError):
    pass


# ── ports ─────────────────────────────────────────────────────────────────────────────────────
@dataclass
class Ports:
    """What the loop needs from the world. Every callable is plain data in, plain data out."""
    #: (metric spec, start, end) -> a Series on a STEP_S grid (NaN where missing)
    metrics: Callable[[Mapping[str, Any], int, int], Any]
    #: (start, end) -> change events [{kind, at, title, ref, source}] (deploys, config changes)
    changes: Callable[[int, int], list[dict[str, Any]]]
    #: (ask, facts) -> the root-cause agent's answer fields
    investigate: Callable[[str, dict[str, Any]], dict[str, Any]]
    #: (brief) -> {"ref": <code task run id>, ...}: a governed BOSS code task was started
    request_build: Callable[[dict[str, Any]], dict[str, Any]]
    #: (ref) -> {"state": <factory_view state>, "pr_url"?: str}
    build_state: Callable[[str], dict[str, Any]]
    #: (ref, the last answer while it was waiting, or None) ->
    #: {"state": "deployed"|"waiting"|"failed", "deployment_id"?: str, "at"?: int}. Called
    #: again while "waiting" (a deploy gate's person, a running deploy) with that answer.
    deploy: Callable[[str, Optional[dict[str, Any]]], dict[str, Any]]
    now: Callable[[], int] = field(default=lambda: int(time.time()))
    #: (recipients, incident) -> None
    notify: Callable[[Sequence[str], Mapping[str, Any]], None] = field(
        default=lambda _who, _inc: None)


class Ledger(Protocol):
    def open_for(self, pack_id: str, task: str) -> Optional[dict[str, Any]]: ...
    def open_incidents(self, pack_id: str) -> list[dict[str, Any]]: ...
    def create(self, incident: dict[str, Any]) -> dict[str, Any]: ...
    def record(self, incident: dict[str, Any], stage: str, *, summary: str,
               evidence: Optional[Mapping[str, Any]] = None) -> dict[str, Any]: ...
    def save(self, incident: dict[str, Any]) -> None: ...


class MemoryLedger:
    """Incidents in memory with an audit list, for tests and dry runs."""

    def __init__(self) -> None:
        self.incidents: dict[str, dict[str, Any]] = {}
        self.audit: list[dict[str, Any]] = []
        self.evidence: dict[str, list[dict[str, Any]]] = {}

    def open_for(self, pack_id: str, task: str) -> Optional[dict[str, Any]]:
        return next((i for i in self.incidents.values() if i["pack_id"] == pack_id
                     and i["task"] == task and i["stage"] not in TERMINAL), None)

    def open_incidents(self, pack_id: str) -> list[dict[str, Any]]:
        return [i for i in self.incidents.values()
                if i["pack_id"] == pack_id and i["stage"] not in TERMINAL]

    def create(self, incident: dict[str, Any]) -> dict[str, Any]:
        incident = {**incident, "id": incident.get("id") or f"inc_pk{len(self.incidents) + 1:04d}"}
        self.incidents[incident["id"]] = incident
        return incident

    def save(self, incident: dict[str, Any]) -> None:
        self.incidents[incident["id"]] = incident

    def record(self, incident: dict[str, Any], stage: str, *, summary: str,
               evidence: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        incident["stage"] = stage
        incident.setdefault("history", []).append({"stage": stage, "summary": summary,
                                                   "at": incident.get("_at")})
        self.incidents[incident["id"]] = incident
        if evidence is not None:
            self.evidence.setdefault(incident["id"], []).append({"stage": stage,
                                                                 **dict(evidence)})
        self.audit.append({"event": f"pack_ops.incident.{stage}", "incident": incident["id"],
                           "pack_id": incident["pack_id"], "task": incident["task"],
                           "summary": summary})
        return incident


# ── detection ─────────────────────────────────────────────────────────────────────────────────
def _meta(metric: Mapping[str, Any]) -> Any:
    from .series import SignalMeta

    return SignalMeta(kind=metric.get("signal") or "other",
                      direction=metric.get("direction") or "both",
                      unit=metric.get("unit"), quantile=metric.get("quantile"))


def _holds(value: float, op: str, target: float) -> bool:
    return {"<": value < target, "<=": value <= target, ">": value > target,
            ">=": value >= target}[op]


def _values(series: Any) -> list[tuple[int, float]]:
    return [(int(t), float(v)) for t, v in zip(series.t, series.v) if not math.isnan(float(v))]


def slo_share(series: Any, slo: Mapping[str, Any]) -> Optional[float]:
    """The share of the series' buckets that meet the SLO target (None when there is no data)."""
    pts = _values(series)
    if not pts:
        return None
    return sum(1 for _, v in pts if _holds(v, slo["op"], float(slo["target"]))) / len(pts)


@dataclass
class Watch:
    """One Vigil task of a pack, with the objects it reads."""
    pack_id: str
    task: dict[str, Any]
    metric: dict[str, Any]
    slo: Optional[dict[str, Any]]
    alert: Optional[dict[str, Any]]
    component: Optional[dict[str, Any]]
    slos_on_signal: list[dict[str, Any]]

    @property
    def name(self) -> str:
        return str(self.task["name"])

    @property
    def params(self) -> dict[str, Any]:
        return dict(self.task.get("params") or {})

    @property
    def mode(self) -> str:
        return str((self.task.get("remediation") or {}).get("mode") or "notify")

    @property
    def verify_for_s(self) -> int:
        return duration_s((self.task.get("remediation") or {}).get("verify_for")
                          or DEFAULT_VERIFY_FOR)

    @property
    def max_attempts(self) -> int:
        return int((self.task.get("remediation") or {}).get("max_attempts") or 2)

    @property
    def archetype(self) -> str:
        return str((self.component or {}).get("archetype") or "")


def watches(pack_id: str, ops: Mapping[str, Any]) -> list[Watch]:
    metrics = {m["name"]: m for m in ops.get("metrics") or []}
    slos = {s["name"]: s for s in ops.get("slos") or []}
    comps = {c["key"]: c for c in ops.get("components") or []}
    out = []
    for t in ops.get("vigil_tasks") or []:
        if not t.get("signal") or t["signal"] not in metrics:
            continue            # a descriptive task (pre-v1): nothing the loop can evaluate
        m = metrics[t["signal"]]
        slo = slos.get(t.get("slo") or "")
        alert = next((a for a in ops.get("alerts") or []
                      if (slo and a.get("slo") == slo["name"]) or a.get("metric") == m["name"]),
                     None)
        out.append(Watch(pack_id, dict(t), dict(m), slo, alert, comps.get(m.get("component")),
                         [s for s in slos.values() if s["metric"] == m["name"]]))
    return out


def _finding(w: Watch, kind: str, start: int, end: int, observed: float,
             expected: Optional[float], detail: str, **extra: Any) -> dict[str, Any]:
    return {"id": f"{w.name}-{start}", "task": w.name, "kind": kind, "signal": w.metric["name"],
            "signal_kind": w.metric.get("signal") or "other", "archetype": w.archetype,
            "component": (w.component or {}).get("key") or "", "start": int(start),
            "end": int(end), "observed": round(float(observed), 6),
            "expected": None if expected is None else round(float(expected), 6),
            "detail": detail, **extra}


def detect_threshold(w: Watch, series: Any) -> Optional[dict[str, Any]]:
    """The SLO's target broken for the alert's whole ``for`` (default 15 minutes)."""
    slo = w.slo
    if not slo:
        return None
    hold = duration_s((w.alert or {}).get("for") or w.params.get("for") or "15m")
    pts = _values(series)
    if not pts:
        return None
    end = pts[-1][0]
    recent = [(t, v) for t, v in pts if t > end - hold]
    if not recent or any(_holds(v, slo["op"], float(slo["target"])) for _, v in recent):
        return None
    start = recent[0][0]
    for t, v in reversed(pts):          # where the breach began
        if _holds(v, slo["op"], float(slo["target"])):
            break
        start = t
    worst = max(v for _, v in recent) if slo["op"] in ("<", "<=") else min(v for _, v in recent)
    return _finding(w, "threshold", start, end + STEP_S, worst, float(slo["target"]),
                    f"{w.metric['name']} broke its SLO ({slo['op']} {slo['target']})",
                    slo=slo["name"])


def detect_anomaly(w: Watch, series: Any, baseline: Any) -> Optional[dict[str, Any]]:
    """Vigil's statistical suite over the window, against the baseline weeks."""
    from .detect.suite import detect
    from .settings import VigilSettings

    found = detect([series], VigilSettings(), baseline=[baseline] if baseline is not None
                   else None)
    want = w.metric.get("direction") or "both"
    hits = [f for f in found if want == "both"
            or (want == "up_bad" and f.direction == "up")
            or (want == "down_bad" and f.direction == "down")]
    if not hits:
        return None
    f = max(hits, key=lambda f: (f.end, f.severity))
    return _finding(w, f"anomaly:{f.kind}", f.start, f.end, f.observed, f.expected,
                    f"{w.metric['name']} {f.direction} {f.magnitude_rel:.1f}x its seasonal "
                    "baseline" if f.magnitude_rel else f"{w.metric['name']} left its baseline",
                    severity=round(float(f.severity), 1), detectors=sorted(f.detectors or {}))


def detect_projection(w: Watch, series: Any, clearance: Any) -> Optional[dict[str, Any]]:
    """SLA breach risk: items due within the horizon that the current clearance rate cannot
    clear in time. ``signal`` counts the items due within ``params.horizon``; ``params.
    clearance_metric`` is items cleared per hour."""
    horizon_h = duration_s(w.params.get("horizon") or "4h") / 3600.0
    due = _values(series)
    rate = _values(clearance) if clearance is not None else []
    if not due or not rate:
        return None
    due_now, rate_now = due[-1][1], max(rate[-1][1], 0.0)
    breaches = int(max(0.0, due_now - rate_now * horizon_h))
    if breaches < int(w.params.get("min_breaches") or 1):
        return None
    return _finding(w, "projection", due[-1][0], due[-1][0] + STEP_S, breaches, 0.0,
                    f"{breaches} item(s) will breach within {w.params.get('horizon') or '4h'} at "
                    "the current clearance rate", breaches=breaches)


def detect_gap(w: Watch, series: Any, start: int, end: int) -> Optional[dict[str, Any]]:
    expected = duration_s(w.params.get("expected_every") or "1h")
    pts = [(t, v) for t, v in _values(series) if v > 0]
    last = pts[-1][0] if pts else start
    if end - last < expected:
        return None
    return _finding(w, "gap", last, end, 0.0, None,
                    f"no {w.metric['name']} for {(end - last) // 60} min", silent_s=end - last)


# ── the loop ──────────────────────────────────────────────────────────────────────────────────
def _facts_for(w: Watch, inc: Mapping[str, Any], changes: list[dict[str, Any]],
               verification: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    f = inc["finding"]
    where = w.archetype or "the app"
    problem = {"id": inc["id"], "title": inc["title"], "start": f["start"], "end": f["end"],
               "services": [where], "regions": [w.pack_id], "signals": [f["signal"]],
               "origin": {"signal": f["signal"], "service": where, "region": w.pack_id},
               "kind": f["kind"]}
    facts: dict[str, Any] = {"problem": problem, "findings": [f], "changes": changes,
                             "hypotheses": [], "logs": {"templates": []},
                             "change_feed": {"configured": True},
                             "investigate": {"runbooks": [r for r in
                                                          [(w.alert or {}).get("runbook")] if r]}}
    if verification:
        facts["previous_fix_did_not_hold"] = dict(verification)
    return facts


def fix_brief(w: Watch, inc: Mapping[str, Any], card: Mapping[str, Any]) -> dict[str, Any]:
    """The governed code task's brief: the card as the brief (as ``rootcause.create_fix``), plus
    the recovery the loop will verify, so the build's acceptance criteria say the same thing."""
    f = inc["finding"]
    target = (f"{w.slo['metric']} {w.slo['op']} {w.slo['target']}" if w.slo
              else f"{f['signal']} back within its seasonal baseline")
    instructions = (
        f"Fix the root cause Vigil found on the {w.pack_id} pack app: '{inc['title']}'.\n\n"
        f"Cause: {card.get('cause')}\nFirst failure: {card.get('first_failure')}\n"
        f"Impact: {card.get('impact')}\nSuggested fix: {card.get('suggested_fix')}\n"
        "Evidence:\n" + "\n".join(f"- {e.get('kind')}: {e.get('title')} {e.get('ref') or ''}"
                                  for e in card.get("evidence") or [])
        + f"\n\nConfidence: {card.get('confidence')}. Verify the cause before changing code; if "
          "the evidence does not hold, say so instead of guessing.\n"
          f"After the deploy, Vigil verifies for {w.verify_for_s // 60} min that {target}.")
    return {"title": f"Fix: {inc['title']}"[:80], "instructions": instructions,
            "kind": "customization" if w.mode == "customization" else "fix",
            "acceptance_criteria": [f"The cause is fixed: {card.get('cause')}"[:300],
                                    f"After the deploy: {target}"[:300]],
            "pack_id": w.pack_id, "task": w.name, "incident_id": inc["id"]}


class Companion:
    """One installed pack's companion. ``tick()`` runs the pack's tasks and moves every open
    incident as far as it can go without waiting on the world (a build, a person, time)."""

    def __init__(self, pack_id: str, ops: Mapping[str, Any], ports: Ports, ledger: Ledger, *,
                 root_cause_ask: Optional[str] = None) -> None:
        from .rootcause import ASK

        self.pack_id = pack_id
        self.ops = ops
        self.ports = ports
        self.ledger = ledger
        self.ask = root_cause_ask or ASK
        self.by_name = {w.name: w for w in watches(pack_id, ops)}
        #: build ref -> its deploy: a joined incident never ships the same build twice
        self._deployed: dict[str, dict[str, Any]] = {}
        self.metrics = {m["name"]: m for m in ops.get("metrics") or []}

    # detection -----------------------------------------------------------------------------
    def evaluate(self, w: Watch, *, start: Optional[int] = None,
                 end: Optional[int] = None) -> Optional[dict[str, Any]]:
        end = end if end is not None else self.ports.now()
        method = w.task.get("method") or "threshold"
        window = duration_s(w.params.get("window") or
                            ("24h" if method == "seasonal_anomaly" else DEFAULT_WINDOW))
        start = start if start is not None else end - window
        series = self.ports.metrics(w.metric, start, end)
        if method == "threshold":
            return detect_threshold(w, series)
        if method == "seasonal_anomaly":
            base = self.ports.metrics(w.metric, start - BASELINE_WEEKS * 7 * 86400, start)
            return detect_anomaly(w, series, base)
        if method == "projection":
            other = self.metrics.get(w.params.get("clearance_metric") or "")
            clear = self.ports.metrics(other, start, end) if other else None
            return detect_projection(w, series, clear)
        if method == "gap":
            return detect_gap(w, series, start, end)
        return None

    def _open(self, w: Watch, finding: dict[str, Any]) -> dict[str, Any]:
        now = self.ports.now()
        where = w.archetype.replace("_", " ") or "app"
        inc = self.ledger.create({
            "pack_id": self.pack_id, "task": w.name, "stage": "detected", "attempts": 0,
            "title": f"{w.name} on the {where}"[:120],
            "severity": (w.alert or {}).get("severity") or "warning",
            "finding": finding, "opened_at": now, "_at": now})
        return self.ledger.record(inc, "detected", summary=finding["detail"],
                                  evidence={"kind": "signal", "finding": finding})

    def _sibling(self, inc: Mapping[str, Any],
                 has: Callable[[Mapping[str, Any]], bool]) -> Optional[dict[str, Any]]:
        """Another open incident of this pack with the same root cause."""
        cause = str((inc.get("card") or {}).get("cause") or "")
        if not cause:
            return None
        return next((o for o in self.ledger.open_incidents(self.pack_id)
                     if o["id"] != inc["id"] and str((o.get("card") or {}).get("cause") or "")
                     == cause and has(o)), None)

    # one step per call; returns False when the incident must wait -------------------------
    def _step(self, inc: dict[str, Any]) -> bool:
        w = self.by_name.get(inc["task"])
        now = self.ports.now()
        inc["_at"] = now
        rec = self.ledger.record
        if w is None:
            rec(inc, "escalated", summary="the pack no longer has this task")
            return False
        stage = inc["stage"]
        if stage == "detected":
            f = inc["finding"]
            lead = duration_s(w.params.get("change_lead") or "6h")
            changes = self.ports.changes(f["start"] - lead, now)
            answer = self.ports.investigate(self.ask, _facts_for(w, inc, changes,
                                                                 inc.get("verification")))
            card = {k: answer.get(k) for k in ("cause", "first_failure", "impact", "evidence",
                                               "confidence", "suggested_fix")}
            card["evidence"] = [e for e in card.get("evidence") or [] if isinstance(e, Mapping)]
            inc["card"] = card
            if not (card.get("cause") and card.get("suggested_fix")):
                rec(inc, "escalated", summary="no root cause the evidence supports",
                    evidence={"kind": "rca_hypothesis", "card": card})
                self.ports.notify(w.task.get("notify") or [], inc)
                return False
            rec(inc, "investigated", summary=str(card["cause"])[:200],
                evidence={"kind": "rca_hypothesis", "card": card})
            return True
        if stage == "investigated":
            if w.mode == "notify":
                self.ports.notify(w.task.get("notify") or [], inc)
                rec(inc, "notified", summary="root cause sent to the owners; no change proposed")
                return False
            inc["brief"] = fix_brief(w, inc, inc["card"])
            rec(inc, "fix_proposed", summary=str(inc["card"]["suggested_fix"])[:200],
                evidence={"kind": "remediation", "brief": inc["brief"]})
            return True
        if stage == "fix_proposed":
            sib = self._sibling(inc, lambda o: bool((o.get("build") or {}).get("ref")) and
                                o["stage"] in ("build_requested", "build_passed", "deployed"))
            if sib is not None:
                # ONE CAUSE, ONE BUILD: the p95 and the error-rate tasks fire on the same bad
                # release; the second incident joins the first one's governed code task.
                inc["attempts"] = int(inc.get("attempts") or 0) + 1
                inc["build"] = {"ref": sib["build"]["ref"], "state": "queued",
                                "joined": sib["id"]}
                rec(inc, "build_requested", summary=f"joined governed code task "
                    f"{sib['build']['ref']} (same cause as {sib['id']})",
                    evidence={"kind": "remediation", "build": inc["build"]})
                return True
            got = self.ports.request_build(inc["brief"])
            if not got.get("ref"):
                inc["build"] = {"refused": str(got.get("error") or "refused")[:300]}
                rec(inc, "escalated", summary="the governed build could not start: "
                    + inc["build"]["refused"], evidence={"kind": "remediation",
                                                         "build": inc["build"]})
                self.ports.notify(w.task.get("notify") or [], inc)
                return False
            inc["attempts"] = int(inc.get("attempts") or 0) + 1
            inc["build"] = {"ref": str(got["ref"]), "state": "queued"}
            rec(inc, "build_requested", summary=f"governed code task {got['ref']}",
                evidence={"kind": "remediation", "build": inc["build"]})
            return True
        if stage == "build_requested":
            st = self.ports.build_state(inc["build"]["ref"])
            state = str(st.get("state") or "")
            inc["build"].update({"state": state, **({"pr_url": st["pr_url"]}
                                                    if st.get("pr_url") else {})})
            if state in BUILD_STOPPED:
                rec(inc, "escalated", summary=f"the governed build stopped ({state})",
                    evidence={"kind": "remediation", "build": inc["build"]})
                self.ports.notify(w.task.get("notify") or [], inc)
                return False
            if state not in BUILD_PASSED:
                return False                     # building, or the PR waits for a person
            rec(inc, "build_passed", summary=f"the governed build is {state}: ready to deploy",
                evidence={"kind": "remediation", "build": inc["build"]})
            return True
        if stage == "build_passed":
            ref = inc["build"]["ref"]
            sib = self._sibling(inc, lambda o: (o.get("build") or {}).get("ref") == ref
                                and bool(o.get("deploy") or o.get("deploy_pending")))
            shipped = self._deployed.get(ref) or (sib or {}).get("deploy")
            got = dict(shipped) if shipped else self.ports.deploy(
                ref, inc.get("deploy_pending") or (sib or {}).get("deploy_pending"))
            state = str(got.get("state") or "")
            if state == "deployed":
                self._deployed[ref] = dict(got)
            if state == "failed":
                rec(inc, "escalated", summary="the deploy failed",
                    evidence={"kind": "remediation", "deploy": dict(got)})
                self.ports.notify(w.task.get("notify") or [], inc)
                return False
            if state != "deployed":
                inc["deploy_pending"] = dict(got)     # a deploy gate's person, or running
                self.ledger.save(inc)
                return False
            inc.pop("deploy_pending", None)
            inc["deploy"] = {**dict(got), "at": int(got.get("at") or now)}
            rec(inc, "deployed", summary=f"deployed {got.get('deployment_id') or ''}".strip(),
                evidence={"kind": "remediation", "deploy": inc["deploy"]})
            return True
        if stage == "deployed":
            since = int(inc["deploy"]["at"])
            if now < since + w.verify_for_s:
                return False                     # the stability window is still running
            v = self.verify(w, inc, since, now)
            inc["verification"] = v
            if v["recovered"]:
                rec(inc, "verified", summary=v["summary"],
                    evidence={"kind": "verification", **v})
                return True
            if int(inc.get("attempts") or 0) >= w.max_attempts:
                rec(inc, "escalated", summary="not recovered after "
                    f"{inc['attempts']} fix(es): {v['summary']}",
                    evidence={"kind": "verification", **v})
                self.ports.notify(w.task.get("notify") or [], inc)
                return False
            # The fix did not hold: investigate again with what the verification saw.
            inc.setdefault("previous_builds", []).append(
                {**inc.pop("build"), "deploy": inc.pop("deploy", None)})
            rec(inc, "detected", summary=f"not recovered: {v['summary']}; investigating again",
                evidence={"kind": "verification", **v})
            return True
        if stage == "verified":
            inc["closed_at"] = now
            rec(inc, "closed", summary="verified recovery; closed")
            return False
        return False

    def verify(self, w: Watch, inc: Mapping[str, Any], since: int, now: int) -> dict[str, Any]:
        """Did the metric recover? Judged from the metric itself over [deploy, now]: the task no
        longer fires on that window, and every SLO on the signal meets its objective there."""
        # Only buckets wholly after the release, plus one to settle (a 5-minute rate straddling
        # the deploy is half the old release).
        since = int(math.ceil(since / STEP_S) * STEP_S) + STEP_S
        series = self.ports.metrics(w.metric, since, now)
        pts = _values(series)
        checks: list[dict[str, Any]] = []
        if not pts:
            return {"recovered": False, "summary": "no data since the deploy", "since": since,
                    "until": now, "checks": []}
        for slo in w.slos_on_signal:
            share = slo_share(series, slo) or 0.0
            checks.append({"check": f"slo:{slo['name']}", "share": round(share, 4),
                           "objective": slo["objective"], "ok": share >= float(slo["objective"])})
        method = w.task.get("method") or "threshold"
        if method == "seasonal_anomaly":
            window = duration_s(w.params.get("window") or "24h")
            again = self.evaluate(w, start=now - window, end=now)
            ongoing = bool(again and again["end"] > since + STEP_S)
            checks.append({"check": "anomaly_after_deploy", "ok": not ongoing,
                           "finding": again if ongoing else None})
        else:
            again = self.evaluate(w, start=since, end=now)
            checks.append({"check": f"{method}_after_deploy", "ok": again is None,
                           "finding": again})
        ok = all(c["ok"] for c in checks)
        last = pts[-1][1]
        summary = (f"{w.metric['name']} recovered: last {round(last, 4)}; "
                   if ok else f"{w.metric['name']} still off: last {round(last, 4)}; ") + \
            ", ".join(f"{c['check']} {'ok' if c['ok'] else 'failing'}" for c in checks)
        return {"recovered": ok, "summary": summary, "since": since, "until": now,
                "checks": checks, "last_value": last,
                "independent": "BOSS's own reading of the metric, not the fixing agent's word"}

    def tick(self) -> list[dict[str, Any]]:
        """Run every task once and advance every open incident. Returns the incidents touched."""
        touched: dict[str, dict[str, Any]] = {}
        for w in self.by_name.values():
            if self.ledger.open_for(self.pack_id, w.name) is not None:
                continue                         # one incident per task at a time
            finding = self.evaluate(w)
            if finding:
                inc = self._open(w, finding)
                touched[inc["id"]] = inc
        for inc in self.ledger.open_incidents(self.pack_id):
            for _ in range(len(STAGES) + 2):
                if not self._step(inc):
                    break
            touched[inc["id"]] = inc
        return list(touched.values())


# ── the scripted engine, with no database (tests and the conformance gate) ────────────────────
def scripted_investigator(ask: str, facts: dict[str, Any]) -> dict[str, Any]:
    """The root-cause ask exactly as the agent step hands it to an engine (the trusted facts as
    ``vigil_<name>:`` context lines, the untrusted ones in the fenced reference block), answered
    by the scripted conformance engine's Vigil script. Only under BOSS_SCRIPTED_ENGINE=1."""
    import os

    from . import scripted
    from .agents import MARK, UNTRUSTED_FACTS, answer_of, reference_block

    if os.environ.get("BOSS_SCRIPTED_ENGINE") != "1":
        raise CompanionError("the scripted investigator runs only under BOSS_SCRIPTED_ENGINE=1")
    trusted = {k: v for k, v in facts.items() if k not in UNTRUSTED_FACTS}
    untrusted = {k: v for k, v in facts.items() if k in UNTRUSTED_FACTS}
    prompt = (f"{MARK} {ask}\n\n"
              + "\n".join(f"vigil_{k}: {json.dumps(v, default=str)}" for k, v in trusted.items())
              + reference_block(untrusted))
    return answer_of(scripted.reply(prompt))


# ── BOSS wiring ───────────────────────────────────────────────────────────────────────────────
def agent_investigator(connection: Any, app_settings: Any, project_id: str,
                       vigil_settings: Any) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    """Vigil's root-cause agent through BOSS's agent step, on the engine and model Vigil settings
    name (``root_cause.engine/model``): budget, ledger, run record and engine contract apply."""
    from .agents import run_agent
    from .engines import agent_engine

    def investigate(ask: str, facts: dict[str, Any]) -> dict[str, Any]:
        engine, model = agent_engine("root_cause", vigil_settings)
        got = run_agent(connection, app_settings, project_id, role="root_cause", engine=engine,
                        model=model, ask=ask, facts=facts,
                        produces=["cause", "first_failure", "impact", "evidence", "confidence",
                                  "suggested_fix"],
                        ref={"step_id": "pack_ops.root_cause"}, actor="vigil")
        return {**got.fields, "engine": got.engine, "model": got.model,
                "agent_run_id": got.agent_run_id}

    return investigate


def governed_build(connection: Any, app_settings: Any, project_id: str, *, actor: str,
                   app_run_id: str = "", repository: str = "",
                   environment: str = "staging") -> tuple[Callable, Callable, Callable]:
    """(request_build, build_state, deploy) on BOSS's own tools: ``create_code_task`` (the normal
    governed pipeline: tests, review, quality gate, a PR a person merges), the build's one state
    word (``get_code_task`` -> factory_view), and ``deploy_app`` under the deploy policy."""
    from ..context import EngineContext
    from ..tools.builtin import build_default_registry

    reg = build_default_registry()
    ctx = EngineContext(settings=app_settings, engine=connection.engine)

    def request_build(brief: dict[str, Any]) -> dict[str, Any]:
        args: dict[str, Any] = {"title": brief["title"], "instructions": brief["instructions"],
                                "acceptance_criteria": brief["acceptance_criteria"]}
        if app_run_id:
            args["extends_run_id"] = app_run_id        # the pack app's next build, onto its app
        if repository:
            args["repository"] = repository
        got = reg.invoke("create_code_task", ctx, project_id=project_id, actor=actor, args=args)
        if not isinstance(got, dict) or got.get("ok") is False:
            return {"ref": "", "error": str((got or {}).get("error") or "refused")}
        return {"ref": str(got.get("run_id") or got.get("task_id") or "")}

    def build_state(ref: str) -> dict[str, Any]:
        got = reg.invoke("get_code_task", ctx, project_id=project_id, actor=actor,
                         args={"run_id": ref})
        run = (got or {}).get("run") or {}
        return {"state": ((got or {}).get("build_state") or {}).get("state") or "",
                "pr_url": run.get("pull_request_url") or run.get("pr_url") or ""}

    def deploy(ref: str, previous: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Start the deploy once (``deploy_app`` PLANS a deployment run, which may wait on its
        policy's approval), then read that run until it succeeded or failed."""
        from sqlalchemy import text

        run_id = str((previous or {}).get("deployment_id") or "")
        if not run_id:
            got = reg.invoke("deploy_app", ctx, project_id=project_id, actor=actor,
                             args={"run_id": ref, "environment": environment}) or {}
            run_id = str(got.get("deployment_run_id") or "")
            if got.get("ok") is False or not run_id or got.get("status") == "failed":
                return {"state": "failed", "error": str(got.get("reason") or got.get("error")
                                                        or "the deploy was refused")[:300]}
            return {"state": "waiting", "deployment_id": run_id,
                    "status": str(got.get("status") or "")}
        with ctx.begin() as c:
            row = c.execute(text(
                "SELECT status, failure_reason, finished_at FROM deployment_runs WHERE id = :i "
                "AND project_id = :p"), {"i": run_id, "p": project_id}).mappings().first()
        if row is None or row["status"] == "failed":
            return {"state": "failed", "deployment_id": run_id,
                    "error": str((row or {}).get("failure_reason") or "no such deployment")[:300]}
        if row["status"] == "succeeded":
            at = row["finished_at"]
            return {"state": "deployed", "deployment_id": run_id,
                    "at": int(at.timestamp()) if at is not None else int(time.time())}
        return {"state": "waiting", "deployment_id": run_id, "status": str(row["status"])}

    return request_build, build_state, deploy


def prometheus_metrics(source: Any, *, app: str) -> Callable[[Mapping[str, Any], int, int], Any]:
    """Metrics from a Vigil Prometheus source (``vigil.sources.prometheus``): the pack metric's
    PromQL with ``$app`` bound, summed into one series on the STEP_S grid."""
    import numpy as np

    from .series import SeriesKey, make_series
    from .sources.base import SignalQuery

    def read(metric: Mapping[str, Any], start: int, end: int) -> Any:
        q = str(metric.get("query") or metric["name"]).replace("$app", app)
        got = source.query_range(SignalQuery(id=metric["name"], query=q, meta=_meta(metric)),
                                 start, end, STEP_S)
        t = np.arange(start - start % STEP_S, end, STEP_S, dtype=np.int64)
        if not got:
            v = np.full(len(t), np.nan)
        else:
            stack = np.vstack([np.interp(t, s.t, s.v, left=np.nan, right=np.nan) for s in got])
            v = np.nansum(stack, axis=0) if len(got) > 1 else stack[0]
        return make_series(SeriesKey(metric["name"], service=metric.get("component")),
                           _meta(metric), STEP_S, t, v)

    return read


def for_install(connection: Any, app_settings: Any, project_id: str, pack_id: str, *,
                metrics: Callable[[Mapping[str, Any], int, int], Any],
                app_run_id: str = "", repository: str = "", environment: str = "staging",
                actor: str = "vigil", store: Any = None,
                investigate: Optional[Callable[[str, dict[str, Any]], dict[str, Any]]] = None
                ) -> Companion:
    """The companion of one installed pack, wired to BOSS: the ops objects the install loaded
    (``packs.ops``), the org's Vigil settings (root-cause engine and model), BOSS's deploy feed,
    the governed build tools, and pack incidents on the incident tables with content on the
    Vigil store. ``metrics`` is the pack app's metric source (``prometheus_metrics`` over the
    bundled or the customer's Prometheus)."""
    from sqlalchemy import text

    from ..packs.ops import ops_of
    from . import settings_store
    from .changes import deploys_from_boss
    from .store import store_from_settings

    org_id = str(connection.execute(text(
        "SELECT w.org_id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
        "WHERE p.id = :p"), {"p": project_id}).scalar() or "")
    if not org_id:
        raise CompanionError(f"no project {project_id!r}")
    ops = ops_of(connection, project_id, pack_id)
    if not ops.get("vigil_tasks"):
        raise CompanionError(f"the {pack_id} pack loaded no Vigil tasks in {project_id}")
    vsettings = settings_store.to_settings(settings_store.get_org(connection, org_id)
                                           .get("settings"))
    request_build, build_state, deploy = governed_build(
        connection, app_settings, project_id, actor=actor, app_run_id=app_run_id,
        repository=repository, environment=environment)
    ports = Ports(
        metrics=metrics,
        changes=lambda start, end: deploys_from_boss(connection, org_id, start, end, set()),
        investigate=investigate or agent_investigator(connection, app_settings, project_id,
                                                      vsettings),
        request_build=request_build, build_state=build_state, deploy=deploy)
    ledger = IncidentLedger(connection, project_id, org_id=org_id,
                            store=store if store is not None else store_from_settings(
                                app_settings), actor=actor)
    return Companion(pack_id, ops, ports, ledger)


class IncidentLedger:
    """Pack incidents as ordinary BOSS incidents (``incidents``, ``incident_evidence``,
    ``remediations``), audited through the event log. Content goes to the Vigil store; rows keep
    ids, stages, references and the content's checksum."""

    STATUS = {"detected": "open", "investigated": "diagnosing", "fix_proposed": "diagnosing",
              "build_requested": "remediating", "build_passed": "remediating",
              "deployed": "remediating", "verified": "resolved", "closed": "resolved",
              "notified": "triaged", "escalated": "triaged"}

    def __init__(self, connection: Any, project_id: str, *, org_id: str, store: Any,
                 actor: str = "vigil") -> None:
        self.c = connection
        self.project_id = project_id
        self.org_id = org_id
        self.store = store
        self.actor = actor

    def _row(self, r: Mapping[str, Any]) -> dict[str, Any]:
        ctx = r["finalize_ctx"]
        ctx = json.loads(ctx) if isinstance(ctx, str) else dict(ctx or {})
        state = dict(ctx.get("pack_ops") or {})
        state.update({"id": r["id"], "title": r["title"], "severity": r["severity"]})
        for key in ("finding", "card", "brief", "verification"):
            ref = state.pop(f"{key}_file", None)
            if ref:
                state[key] = json.loads(self.store.read(ref["key"]).decode())
        return state

    def _select(self, where: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        from sqlalchemy import text

        rows = self.c.execute(text(
            "SELECT id, title, severity, finalize_ctx FROM incidents WHERE project_id = :p "
            "AND finalize_ctx ? 'pack_ops' AND " + where + " ORDER BY first_seen"),
            {"p": self.project_id, **params}).mappings().all()
        return [self._row(r) for r in rows]

    def open_for(self, pack_id: str, task: str) -> Optional[dict[str, Any]]:
        got = self._select("finalize_ctx->'pack_ops'->>'pack_id' = :k AND "
                           "finalize_ctx->'pack_ops'->>'task' = :t AND "
                           "NOT (finalize_ctx->'pack_ops'->>'stage' = ANY(:term))",
                           {"k": pack_id, "t": task, "term": sorted(TERMINAL)})
        return got[0] if got else None

    def open_incidents(self, pack_id: str) -> list[dict[str, Any]]:
        return self._select("finalize_ctx->'pack_ops'->>'pack_id' = :k AND "
                            "NOT (finalize_ctx->'pack_ops'->>'stage' = ANY(:term))",
                            {"k": pack_id, "term": sorted(TERMINAL)})

    def _put(self, inc: Mapping[str, Any], name: str, body: Any) -> dict[str, str]:
        from .store import run_prefix

        day = time.strftime("%Y-%m-%d", time.gmtime(int(inc.get("opened_at") or time.time())))
        prefix = run_prefix(self.org_id, f"packops-{inc['pack_id']}", day, inc["id"])
        data = json.dumps(body, default=str, sort_keys=True).encode()
        key = f"{prefix}/{name}.json"
        self.store.put(key, data)
        return {"key": key, "sha256": hashlib.sha256(data).hexdigest()}

    def create(self, incident: dict[str, Any]) -> dict[str, Any]:
        from sqlalchemy import text

        from ..services.core import make_id

        inc_id = make_id("inc")
        incident = {**incident, "id": inc_id}
        self.c.execute(text(
            "INSERT INTO incidents (id, project_id, dedupe_key, title, service, severity, "
            "status, confidence, signal_count, finalize_ctx) VALUES (:id, :p, :d, :t, :s, :sev, "
            "'open', 0, 1, CAST(:ctx AS jsonb))"),
            {"id": inc_id, "p": self.project_id,
             "d": f"pack_ops:{incident['pack_id']}:{incident['task']}:{inc_id}",
             "t": incident["title"], "s": incident["finding"].get("archetype") or "",
             "sev": incident["severity"] if incident["severity"] in ("info", "warning",
                                                                     "critical") else "warning",
             "ctx": json.dumps({"pack_ops": {}})})
        return incident

    def _state(self, incident: Mapping[str, Any]) -> dict[str, Any]:
        state = {k: v for k, v in incident.items()
                 if k not in ("finding", "card", "brief", "verification", "id", "title",
                              "severity", "history", "_at")}
        for key in ("finding", "card", "brief", "verification"):
            if incident.get(key) is not None:
                state[f"{key}_file"] = self._put(incident, key, incident[key])
        return state

    def save(self, incident: dict[str, Any]) -> None:
        """Keep a waiting incident's references (a pending deploy) without a new stage."""
        from sqlalchemy import text

        self.c.execute(text(
            "UPDATE incidents SET finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) || "
            "CAST(:ctx AS jsonb) WHERE id = :i"),
            {"i": incident["id"],
             "ctx": json.dumps({"pack_ops": self._state(incident)}, default=str)})

    def record(self, incident: dict[str, Any], stage: str, *, summary: str,
               evidence: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        from sqlalchemy import text

        from ..services.core import emit_event, make_id

        incident["stage"] = stage
        state = self._state(incident)
        self.c.execute(text(
            "UPDATE incidents SET status = :s, last_seen = now(), finalize_ctx = "
            "COALESCE(finalize_ctx, '{}'::jsonb) || CAST(:ctx AS jsonb) WHERE id = :i"),
            {"s": self.STATUS[stage], "i": incident["id"],
             "ctx": json.dumps({"pack_ops": state}, default=str)})
        ref_file: dict[str, str] = {}
        if evidence is not None:
            ref_file = self._put(incident, f"evidence-{stage}-{int(time.time() * 1000)}",
                                 dict(evidence))
            self.c.execute(text(
                "INSERT INTO incident_evidence (id, incident_id, kind, ref, payload) VALUES "
                "(:id, :i, :k, :r, CAST(:p AS jsonb))"),
                {"id": make_id("ev"), "i": incident["id"],
                 "k": str(evidence.get("kind") or "context"), "r": stage,
                 "p": json.dumps({"file": ref_file, "stage": stage})})
        build = incident.get("build") or {}
        if stage == "build_requested" and build.get("ref"):
            self.c.execute(text(
                "INSERT INTO remediations (id, project_id, incident_id, code_task_run_id, "
                "status) VALUES (:id, :p, :i, :r, 'running')"),
                {"id": make_id("rem"), "p": self.project_id, "i": incident["id"],
                 "r": build["ref"]})
        elif build.get("ref") and stage in ("build_passed", "escalated", "closed"):
            self.c.execute(text(
                "UPDATE remediations SET status = :s, pull_request_url = COALESCE(:pr, "
                "pull_request_url), updated_at = now() WHERE incident_id = :i AND "
                "code_task_run_id = :r"),
                {"s": {"build_passed": "completed", "closed": "completed"}.get(stage, "failed"),
                 "pr": build.get("pr_url") or None, "i": incident["id"], "r": build["ref"]})
        # The audit: ids, stage and references only (never the card's prose).
        emit_event(self.c, self.project_id, f"pack_ops.incident.{stage}", self.actor,
                   "incident", incident["id"],
                   {"pack_id": incident["pack_id"], "task": incident["task"], "stage": stage,
                    "code_task": build.get("ref") or "", "evidence_sha256":
                    ref_file.get("sha256", "")})
        return incident


__all__ = ["BUILD_PASSED", "BUILD_STOPPED", "Companion", "CompanionError", "IncidentLedger",
           "MemoryLedger", "Ports", "STAGES", "TERMINAL", "Watch", "agent_investigator",
           "detect_anomaly", "detect_gap", "detect_projection", "detect_threshold", "fix_brief",
           "for_install",
           "governed_build", "prometheus_metrics", "scripted_investigator", "slo_share",
           "watches"]
