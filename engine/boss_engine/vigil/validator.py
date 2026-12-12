"""The validator agent (DESIGN §7 step 7): plugged into ``capabilities.ADJUDICATOR``.

The deterministic checks (``verify``) decide every finding they agree on. The agent is asked
ONLY about findings whose checks disagree (``verify.disagreements``), one agent run per finding,
on the validator engine and model from Vigil settings, with read-only metric tools. It answers
``confirmed``, ``rejected`` or ``inconclusive`` with a one-line reason, and may move the
finding's start and end (within ``MAX_SHIFT_S``). Tokens and cost are recorded on the finding's
verdict (``validation.jsonl``) and summed into the report's cost.

When the agent cannot run (no engine, a refused budget, an answer it did not give), the finding
stays inconclusive and says why: never a guessed verdict.
"""
from __future__ import annotations

from . import runlog

from typing import TYPE_CHECKING, Any, Mapping, Sequence

if TYPE_CHECKING:  # verify imports numpy; this module is imported at API boot
    from .verify import Verdict

#: At most this many disagreements are put to the agent in one run; the rest stay inconclusive.
MAX_PER_RUN = 25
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


def adjudicate(connection: Any, app_settings: Any, project_id: str, folder: Any,
               open_: Sequence[Verdict], findings: Sequence[Any], scope: Mapping[str, Any]
               ) -> list[Verdict]:
    """The agent's verdicts on the disagreements it was asked about (``open_``), ONE PASS: each
    agent runs on the worker (vigil.jobs, idempotent by finding); while any is still going this
    raises ``CapabilityWaitError`` so the step waits without holding its lease."""
    from ..services.workflow_capability_runner import CapabilityWaitError
    from . import agents, jobs
    from .settings import VigilSettings
    from .verify import Verdict

    settings = VigilSettings.from_dict(scope.get("settings") or {})
    engine, model = settings.validator.engine, settings.validator.model
    by_id = {f.id: f for f in findings}
    skills = health_skill_keys(scope)
    run_id = str(scope.get("vigil_run_id") or "")
    out: list[Verdict] = []
    pending = 0
    for n, v in enumerate(open_):
        f = by_id.get(v.finding_id)
        if f is None:
            continue
        if n >= MAX_PER_RUN:
            v.note = (f"checks disagree; the validator agent takes at most {MAX_PER_RUN} per run "
                      "and this one was not reached")
            out.append(v)
            continue
        ask = ("VALIDATOR. One finding's deterministic checks disagree. Read the finding and "
               "its checks (vigil_finding, vigil_checks). You may read its series "
               f"(vigil_series with run_id {run_id} and finding_id {f.id}) and re-query it at a "
               "finer step (vigil_requery). Decide: confirmed (a real change in the system), "
               "rejected (an artefact: missing data, a restart, an expected change), or "
               "inconclusive (the evidence does not decide it). Give a one-line reason. If the "
               "window is wrong, give the corrected start and end as epoch seconds.")
        runlog.say(f"validate {f.id} → agent ({engine}{'/' + model if model else ''}) · {n + 1} of {min(len(open_), MAX_PER_RUN)}",
                   finding=f.id)
        try:
            st = jobs.step(
                connection, app_settings, project_id, key=f"{run_id}:val:{f.id}",
                role="validator", engine=engine, model=model, ask=ask, skills=skills,
                facts={"finding": finding_facts(f), "checks": [c.as_dict() for c in v.checks],
                       "run": {"vigil_run_id": run_id}},
                produces=["verdict", "reason", "start", "end"], max_steps=8)
        except Exception as error:  # noqa: BLE001 — the finding stays inconclusive, and says why
            runlog.say(f"validate {f.id} · the agent could not run · {runlog.error_words(error)}",
                       level="error", finding=f.id)
            v.note = f"checks disagree; the validator agent could not run: {str(error)[:200]}"
            out.append(v)
            continue
        if st["status"] != "ended":
            pending += 1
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
    if pending:
        raise CapabilityWaitError(
            f"waiting for {pending} validator agent run(s) on the worker ({engine}"
            f"{' · ' + model if model else ''})", wait_seconds=jobs.WAIT_SECONDS,
            kind="agent_run")
    return out


def health_skill_keys(scope: Mapping[str, Any]) -> list[str]:
    """The task's health skills (by skill key) the agents are given through role_skills."""
    return [str(s["skill_key"]) for s in (scope.get("health_model") or {}).get("skills") or []
            if isinstance(s, Mapping) and s.get("skill_key")]
