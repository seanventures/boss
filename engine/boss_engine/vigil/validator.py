"""The validator agent (DESIGN §7 step 7): plugged into ``capabilities.ADJUDICATOR``.

The deterministic checks (``verify``) decide every finding they agree on. The agent is asked
ONLY about findings whose checks disagree (``verify.disagreements``), one agent run per finding,
on the validator engine and model from Vigil settings, with read-only metric tools. It answers
``confirmed``, ``rejected`` or ``inconclusive`` with a one-line reason, and may move the
finding's start and end (within ``MAX_SHIFT_S``). Tokens and cost are recorded on the finding's
verdict (``validation.jsonl``) and summed into the report's cost.

When the agent cannot run (no engine, a refused budget, an answer it did not give), the finding
stays inconclusive and says why: never a guessed verdict.

THE RUN'S VALIDATION BUDGET (v1.5.3, ``validator.budget_usd``, $1 by default). The agent is a
cost, so it is spent where it is worth most: findings on a Sev2 line or a thresholded signal
first, then by severity (``priority``); never a finding whose series a threshold breach already
confirmed in the same window (``confirmed_by_threshold`` settles those without the agent). An
agent is admitted only while what the run's validator agents spent, plus an estimate for each
one still going and the next, fits the budget; every finding left is labelled
``not agent-checked`` in the report, with the budget it ran out of.
"""
from __future__ import annotations

from . import runlog

from typing import TYPE_CHECKING, Any, Mapping, Sequence

if TYPE_CHECKING:  # verify imports numpy; this module is imported at API boot
    from .verify import Verdict

#: At most this many disagreements are put to the agent in one run; the rest stay inconclusive.
MAX_PER_RUN = 25
#: What one validator agent run is reckoned to cost before it has run (the egress evaluation's
#: mean was $0.36 a run); the spent amount is the real one (jobs.spent_on).
ESTIMATE_USD = 0.40
#: At most this many validator agents run at once for one run (the budget is checked before each).
CONCURRENCY = 2
NOT_AGENT_CHECKED = "not agent-checked"
#: How far the agent may move a finding's start or end.
MAX_SHIFT_S = 6 * 3600
VERDICTS = ("confirmed", "rejected", "inconclusive")


def finding_facts(f: Any) -> dict[str, Any]:
    d = f.to_dict()
    return {k: d.get(k) for k in ("id", "kind", "direction", "start", "end", "peak_ts", "observed",
                                  "expected", "band_lo", "band_hi", "z", "p_value",
                                  "magnitude_rel", "duration_s", "severity", "detectors", "notes")
            } | {"signal": f.key.signal, "region": f.key.region, "service": f.key.service}


def _bounds(fields: Mapping[str, Any], f: Any) -> dict[str, int] | None:
    try:
        start, end = int(fields.get("start")), int(fields.get("end"))
    except (TypeError, ValueError):
        return None
    if end <= start or abs(start - int(f.start)) > MAX_SHIFT_S or abs(end - int(f.end)) > MAX_SHIFT_S:
        return None
    if (start, end) == (int(f.start), int(f.end)):
        return None
    return {"start": start, "end": end}


def threshold_signals(scope: Mapping[str, Any]) -> set[str]:
    """The task's signals that carry a Sev2 or Sev3 line."""
    from . import pipeline as pl

    out = set()
    for sig in scope.get("signals") or []:
        if not isinstance(sig, Mapping):
            continue
        th = sig.get("threshold") if isinstance(sig.get("threshold"), Mapping) else None
        if th is not None:
            if not th.get("conflict") and (th.get("sev2") is not None
                                           or th.get("sev3") is not None):
                out.add(str(sig.get("id")))
            continue
        try:
            _draft, meta = pl._meta_of(sig)
        except Exception:  # noqa: BLE001 — a signal that cannot be read carries no line
            continue
        if meta.sev2 is not None or meta.sev3 is not None:
            out.add(str(sig.get("id")))
    return out


def priority(f: Any, backed: set[str]) -> tuple:
    """The agent's queue order (expected value, not file order): a finding on a Sev2 line or a
    thresholded signal first, then the most severe, then by id (stable)."""
    on_line = getattr(f, "sev", None) in ("sev2", "sev3") or f.key.signal in backed
    return (0 if on_line else 1, -int(getattr(f, "severity", 0) or 0), str(f.id))


def confirmed_by_threshold(open_: Sequence[Verdict], findings: Sequence[Any],
                           verdicts: Sequence[Verdict]) -> list[Verdict]:
    """Disagreements whose series a CONFIRMED threshold breach covers in the same window and in
    the same direction: the Sev line already says it is real, so they are confirmed without the
    agent."""
    from .verify import Verdict

    by_id = {f.id: f for f in findings}
    vmap = {v.finding_id: v for v in verdicts}
    lines = [f for f in findings if f.kind == "threshold"
             and vmap.get(f.id) is not None and vmap[f.id].verdict == "confirmed"]
    out = []
    for v in open_:
        f = by_id.get(v.finding_id)
        if f is None or f.kind == "threshold":
            continue
        # The SAME WAY as the breach: a dip during an upward breach is another matter.
        hit = next((t for t in lines if t.key == f.key and t.direction == f.direction
                    and t.start <= f.end and f.start <= t.end), None)
        if hit is not None:
            out.append(Verdict(v.finding_id, "confirmed", list(v.checks),
                               note=f"confirmed without the agent: the {hit.sev or 'threshold'} "
                                    "line on this series is breached in the same window"))
    return out


def adjudicate(connection: Any, app_settings: Any, project_id: str, folder: Any,
               open_: Sequence[Verdict], findings: Sequence[Any], scope: Mapping[str, Any]
               ) -> list[Verdict]:
    """The agent's verdicts on the disagreements it was asked about (``open_``), ONE PASS: each
    agent runs on the worker (vigil.jobs, idempotent by finding); while any is still going this
    raises ``CapabilityWaitError`` so the step waits without holding its lease. Queued by
    ``priority``, admitted within the run's ``validator.budget_usd``; the rest are labelled
    ``not agent-checked``."""
    from ..services.workflow_capability_runner import CapabilityWaitError
    from . import agents, jobs
    from .settings import VigilSettings
    from .verify import Verdict

    settings = VigilSettings.from_dict(scope.get("settings") or {})
    engine, model = settings.validator.engine, settings.validator.model
    budget = float(settings.validator.budget_usd)
    by_id = {f.id: f for f in findings}
    skills = health_skill_keys(scope)
    run_id = str(scope.get("vigil_run_id") or "")
    backed = threshold_signals(scope)
    queue = sorted((v for v in open_ if v.finding_id in by_id),
                   key=lambda v: priority(by_id[v.finding_id], backed))
    spent = float(jobs.spent_on(connection, project_id, f"{run_id}:val:")["usd"]) \
        if connection is not None else 0.0
    out: list[Verdict] = []
    running = 0          # admitted and still going
    deferred = 0         # within the budget, waiting for a free slot

    def not_checked(v: Verdict, why: str) -> None:
        v.label = NOT_AGENT_CHECKED
        v.note = f"checks disagree; {NOT_AGENT_CHECKED}: {why}"
        out.append(v)

    for n, v in enumerate(queue):
        f = by_id[v.finding_id]
        key = f"{run_id}:val:{f.id}"
        started = connection is not None and jobs.find(connection, project_id, key) is not None
        if not started:
            if n >= MAX_PER_RUN:
                not_checked(v, f"the validator agent takes at most {MAX_PER_RUN} per run")
                continue
            if budget >= 0 and spent + ESTIMATE_USD * (running + deferred + 1) > budget:
                not_checked(v, f"the run's validation budget (${budget:.2f}) is used "
                               f"(${spent:.2f} spent); raise it in Vigil settings › Validation")
                continue
            if running >= CONCURRENCY:
                # Admitted on a later pass, once one of these has ended (the budget is checked
                # again then, against what they really spent).
                deferred += 1
                continue
        ask = ("VALIDATOR. One finding's deterministic checks disagree. Read the finding and "
               "its checks (vigil_finding, vigil_checks). You may read its series "
               f"(vigil_series with run_id {run_id} and finding_id {f.id}) and re-query it at a "
               "finer step (vigil_requery). Decide: confirmed (a real change in the system), "
               "rejected (an artefact: missing data, a restart, an expected change), or "
               "inconclusive (the evidence does not decide it). Give a one-line reason. If the "
               "window is wrong, give the corrected start and end as epoch seconds.")
        if not started:
            runlog.say(f"validate {f.id} → agent ({engine}{'/' + model if model else ''}) · "
                       f"{n + 1} of {len(queue)} · ${spent:.2f} of ${budget:.2f} budget",
                       finding=f.id)
        try:
            st = jobs.step(
                connection, app_settings, project_id, key=key,
                role="validator", engine=engine, model=model, ask=ask, skills=skills,
                facts={"finding": finding_facts(f), "checks": [c.as_dict() for c in v.checks],
                       "run": {"vigil_run_id": run_id}},
                produces=["verdict", "reason", "start", "end"], max_steps=8,
                # CAPPED AT THE ESTIMATE the budget admits it on, so one run cannot overshoot.
                max_usd=ESTIMATE_USD, kg_scope=agents.kg_scope_of(scope))
        except Exception as error:  # noqa: BLE001 — the finding stays inconclusive, and says why
            runlog.say(f"validate {f.id} · the agent could not run · {runlog.error_words(error)}",
                       level="error", finding=f.id)
            v.note = f"checks disagree; the validator agent could not run: {str(error)[:200]}"
            out.append(v)
            continue
        if st["status"] != "ended":
            running += 1
            continue
        ans = st["answer"]
        verdict = str(ans.fields.get("verdict") or "").strip().lower()
        runlog.say(f"validate {f.id} · {verdict or 'no verdict'} · {int(ans.tokens or 0)} tok · "
                   f"${float(ans.cost_usd or 0):.3f}", finding=f.id, agent_run=ans.agent_run_id,
                   level="info" if verdict in VERDICTS else "warn")
        if verdict not in VERDICTS:
            v.note = f"checks disagree; the validator agent gave no verdict ({ans.reason})"[:300]
            v.cost = ans.cost()
            out.append(v)
            continue
        out.append(Verdict(
            v.finding_id, verdict, list(v.checks),
            adjudicated_by=f"agent:{agents.ROLES['validator']['key']} ({ans.engine}"
                           f"{'/' + ans.model if ans.model else ''})",
            note=str(ans.fields.get("reason") or ans.reason or "")[:300],
            cost=ans.cost(), bounds=_bounds(ans.fields, f)))
    if running or deferred:
        raise CapabilityWaitError(
            f"waiting for {running + deferred} validator agent run(s) on the worker ({engine}"
            f"{' · ' + model if model else ''}) · ${spent:.2f} of the ${budget:.2f} "
            "validation budget spent", wait_seconds=jobs.WAIT_SECONDS, kind="agent_run")
    return out


def health_skill_keys(scope: Mapping[str, Any]) -> list[str]:
    """The task's health skills (by skill key) the agents are given through role_skills."""
    return [str(s["skill_key"]) for s in (scope.get("health_model") or {}).get("skills") or []
            if isinstance(s, Mapping) and s.get("skill_key")]
