"""Whether a capability's work HAPPENED — one verdict per capability, beside the catalogue.

WHY THIS EXISTS. A failed step now stops its run (boss-1, 2026-10-02: research died, was
recorded succeeded, and the workflow walked on into a panel and a build). But "failed" was still
decided by a handful of generic checks in the runner — a returned `status` in a short list, or
`ok: false` — and the real tools do not all speak that way. The review of that change found:

  * `smoke_test` calls `http_probe`, which reports a dead app as `{"status": 503}` or
    `{"status": None, "error": "ConnectionRefusedError..."}`. Neither is `ok: false`, neither
    status is in the list, so a smoke test of an app that was down went GREEN and the run went
    on. The capability's own `expect_status` input was read by nothing at all.
  * `deploy`, `redeploy` and `retry_build` start work that finishes later, and nothing waited
    for it. `deploy_app` answers `{"status": "planned"}` and `retry_code_task` answers
    `{"status": "retried"}`, so those steps went green the moment the work was ACCEPTED, and a
    deployment or rebuild that then failed never reached the step.

So every capability in the catalogue now has an explicit verdict here: a function that reads
what that capability's work really returned and says SUCCEEDED, FAILED or AWAITING. The runner
applies it to every capability step (`workflow_capability_runner.execute_step`), and
`test_a_failed_step_stops_the_run.py` refuses a catalogue entry without one — so a new
capability cannot ship until somebody has written down how its failure looks.

`FAILURE_SHAPES` records, beside each tool-backed capability, what its tool ACTUALLY returns when
the work did not happen. The enforcing test drives the runner with those shapes rather than a
generic `{"status": "failed"}` no real tool produces, and a second test proves each recorded
shape is what the real tool returns.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

SUCCEEDED = "succeeded"
FAILED = "failed"
#: Started, not finished: the step parks against `await` and `resume_awaited` decides later.
AWAITING = "awaiting"


@dataclass(frozen=True)
class Verdict:
    outcome: str
    #: The sentence the step records when it failed. Empty otherwise.
    reason: str = ""
    #: Fields the capability declares it produces, read out of the tool's own shape.
    produced: Mapping[str, Any] = field(default_factory=dict)


#: Statuses that mean THE WORK DID NOT HAPPEN, however politely the work says so.
DID_NOT_SHIP = frozenset({"failed", "blocked", "refused", "error"})


def _reason(result: Mapping[str, Any]) -> str:
    """The cause, from wherever this tool put it. `deploy_build` says `reason`, the deploy
    connector says `problems`, most tools say `error`."""
    problems = result.get("problems")
    if isinstance(problems, (list, tuple)) and problems:
        return "; ".join(
            str(p.get("detail") or p.get("message") or p.get("reason") or p)
            if isinstance(p, dict) else str(p) for p in problems)
    for key in ("error", "reason", "message", "note"):
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _status(result: Mapping[str, Any]) -> str:
    value = result.get("status")
    return value.strip().lower() if isinstance(value, str) else ""


def _refused(result: Mapping[str, Any]) -> Verdict | None:
    """The failure every tool may report, however it reports it."""
    if result.get("ok") is False or _status(result) in DID_NOT_SHIP:
        return Verdict(FAILED, _reason(result) or "the work reported that it did not happen")
    return None


#: The answers an awaited capability may give when there was nothing to wait for: the work was
#: found already finished (the runner's `_DONE_STATUSES`), adopted from the run, or the phase
#: does not apply to this run at all ("no research phase — the build was already running").
FINISHED_ALREADY = frozenset({"completed", "succeeded", "observed", "skipped",
                              "not_applicable", "adopted"})


# ── The verdicts ──────────────────────────────────────────────────────────────────────────────

def awaited_work(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """Work that is started now and finishes later: research, a panel, a build, a preview,
    PLRR's repair, a deployment, a redeploy, a rebuild.

    The only success available at this moment is "nothing needed doing" — a phase that does not
    apply, or work that was adopted already finished. Anything else must hand back something to
    WAIT on; work that was accepted and gave no handle has not succeeded, it has vanished.
    """
    refused = _refused(result)
    if refused:
        return refused
    status = _status(result)
    if status == AWAITING and isinstance(result.get("await"), dict):
        return Verdict(AWAITING)
    if status in FINISHED_ALREADY:
        return Verdict(SUCCEEDED)
    return Verdict(FAILED, _reason(result) or (
        f"the work was accepted ({status or 'no status'}) but handed back nothing to wait "
        f"on, so this step cannot tell whether it ever finished"))


def answered_gate(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """An approval reaches the runner only when the run already holds the answer."""
    if _status(result) in ("adopted", "not_applicable"):
        return Verdict(SUCCEEDED)
    return _refused(result) or Verdict(FAILED, "nobody has answered this approval")


def observed(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """review, test, monitor: a reading of what the build's own pipeline recorded. Findings are
    reported on a SUCCEEDED step (the inner pipeline already decided they do not block); only a
    reading that failed is a failure."""
    return _refused(result) or Verdict(SUCCEEDED)


def written(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """report, document: a record the runner writes itself. Written means it has an id."""
    refused = _refused(result)
    if refused:
        return refused
    if result.get("artifact_id") or result.get("document_id"):
        return Verdict(SUCCEEDED)
    return Verdict(FAILED, "nothing was written — the record has no id")


def investigated(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """investigate_incident: done when there is a brief to build the fix from."""
    refused = _refused(result)
    if refused:
        return refused
    if str(result.get("incident_brief") or "").strip():
        return Verdict(SUCCEEDED)
    return Verdict(FAILED, _reason(result) or "the investigation produced no brief")


def packed(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """monitoring_pack: done when the release carries a pack (it has rules, written now or
    already on the branch), or when monitoring_gate is warn and the step said why there is none."""
    refused = _refused(result)
    if refused:
        return refused
    if _status(result) == "not_applicable":
        return Verdict(SUCCEEDED)
    # The pack's rules are what the release ships. A commit is not required: a retry, or an
    # "Add a feature" run whose pack already covers the app, finds nothing new to write and
    # its pack is on the branch already (wfr_723213d8 deadlettered on exactly that).
    pack = result.get("pack") if isinstance(result.get("pack"), Mapping) else {}
    if pack.get("rules"):
        return Verdict(SUCCEEDED)
    return Verdict(FAILED, _reason(result) or "no monitoring pack was written")


def incident_reported(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """incident_report: done when the report exists (it is stored with the incident)."""
    refused = _refused(result)
    if refused:
        return refused
    if str(result.get("report_markdown") or "").strip():
        return Verdict(SUCCEEDED)
    return Verdict(FAILED, _reason(result) or "no incident report was written")


def scanned(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """scan_business_rules: done when the scan reports why it stopped. Proposing no rule is a
    finding, not a failure; an engine that failed mid-scan is a failure, in its words."""
    refused = _refused(result)
    if refused:
        return refused
    if not result.get("scan_id") or not result.get("stopped_by"):
        return Verdict(FAILED, _reason(result) or "the scan reported nothing")
    if result.get("stopped_by") == "engine_failed" and not result.get("rules_proposed"):
        report = result.get("report") if isinstance(result.get("report"), Mapping) else {}
        return Verdict(FAILED, str(report.get("stopped_reason") or "the engine failed"))
    return Verdict(SUCCEEDED)


def commissions_nothing(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """video_edit, social_publish as bare capabilities: no tool performs them, so the runner
    records an honest `recorded` no-op that says so in its note. The work, when there is any,
    belongs to the skill or custom step the workflow binds instead."""
    return _refused(result) or Verdict(SUCCEEDED)


def notified(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """notify: sent, skipped visibly, or failed — never a green no-op.

    It used to be judged by `commissions_nothing`: no tool, `status: recorded`, succeeded. Three
    catalogue templates ended by telling nobody and Deprecation / Sunset's whole announcement
    went nowhere before a seven-day wait (boss-1 map, 2026-10-02). Now the runner sends it:
    `posted` means a receipt exists; `not_applicable` means no channel was given and the step
    says so (the console shows it as skipped, not ✓); anything else did not reach anybody.
    """
    refused = _refused(result)
    if refused:
        return refused
    if _status(result) == "not_applicable":
        return Verdict(SUCCEEDED)
    if result.get("posted") is True:
        return Verdict(SUCCEEDED)
    return Verdict(FAILED, _reason(result) or "nothing was sent, so nobody was told")


def smoke_test(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """`http_probe` reports an HTTP status, or `status: None` with an `error` when nothing
    answered. It never says `ok: false` for a dead app, which is how a smoke test of an app that
    was down went green. The capability declares `expect_status`; without one, any 2xx passes."""
    if result.get("ok") is False:
        return Verdict(FAILED, _reason(result) or "the probe could not run")
    code = result.get("status")
    if isinstance(code, str):
        # Not http_probe's shape at all — judged by the words every tool may use.
        return _refused(result) or Verdict(FAILED, f"the probe reported {code!r}, not a status")
    produced = {"status_code": code if isinstance(code, int) else None,
                "latency_ms": result.get("ms"),
                "reachable": isinstance(code, int)}
    url = result.get("url") or inputs.get("url") or "the app"
    if not isinstance(code, int):
        return Verdict(FAILED, f"{url} did not answer: "
                               f"{result.get('error') or 'no response'}", produced)
    expected = inputs.get("expect_status")
    try:
        wanted = int(expected) if expected not in (None, "") else None
    except (TypeError, ValueError):
        return Verdict(FAILED, f"expect_status {expected!r} is not an HTTP status code", produced)
    ok = code == wanted if wanted is not None else 200 <= code < 300
    if not ok:
        return Verdict(FAILED, f"{url} answered {code}, expected "
                               f"{wanted if wanted is not None else 'a 2xx'}", produced)
    return Verdict(SUCCEEDED, "", produced)


def contract_test(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """`contract_test` ran every case and counted; `ok: False` means the cases could not be run
    as written. One failed case is a failed contract — the reason names the cases, and the
    table travels on the step as `results_table` for the PR comment that follows."""
    refused = _refused(result)
    if refused:
        return refused
    produced = {name: result.get(name) for name in
                ("passed", "failed", "total", "results_table", "failed_cases", "dropped_cases")
                if name in result}
    failed = result.get("failed")
    if not isinstance(failed, int) or not isinstance(result.get("total"), int):
        return Verdict(FAILED, "the contract test reported no counts", produced)
    # A CASE AN AGENT DROPPED (contract_remedy: unreachable as written) is said on the verdict,
    # with its reason: "11/12 — 1 case dropped: <reason>", never silently fewer cases.
    dropped = [d for d in (result.get("dropped_cases") or []) if isinstance(d, Mapping)]
    said = ""
    if dropped:
        of = int(result["total"]) + len(dropped)
        said = (f"{int(result.get('passed') or 0)}/{of} — {len(dropped)} case"
                f"{'s' if len(dropped) != 1 else ''} dropped: "
                + "; ".join(f"{d.get('name')}: {d.get('reason')}" for d in dropped))[:900]
        produced["note"] = said
    if failed:
        names = ", ".join(str(n) for n in (result.get("failed_cases") or [])[:8]) or "see table"
        return Verdict(FAILED, f"{failed} of {result['total']} contract case(s) failed: {names}"
                       + (f" ({said})" if said else ""), produced)
    if not result["total"]:
        return Verdict(FAILED, "no contract cases ran", produced)
    return Verdict(SUCCEEDED, "", produced)


def github_comment(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """`github_comment`: a comment exists (`posted`, with its URL) or nothing was said."""
    refused = _refused(result)
    if refused:
        return refused
    if result.get("posted") is True and result.get("comment_url"):
        return Verdict(SUCCEEDED, "", {"comment_url": result.get("comment_url")})
    return Verdict(FAILED, _reason(result) or "no comment was posted")


def fix_pr(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """`github_open_fix_pr`: a pull request exists, or it does not."""
    refused = _refused(result)
    if refused:
        return refused
    if result.get("pull_request_url"):
        return Verdict(SUCCEEDED, "", {"pull_request_url": result.get("pull_request_url")})
    return Verdict(FAILED, _reason(result) or "no pull request was opened")


def finished_tool(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """teardown_preview, cost_check: one call that finishes in the call."""
    return _refused(result) or Verdict(SUCCEEDED)


def role_agent(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """trace_regulation and the banking_regulatory_compliance role-agent steps
    (clause_intake, compliance_assessment, compliance_orchestration, lane_confirmation,
    remediation_package, compliance_closure): work the runner performs itself, which writes an
    `inferred` proposal a person later reviews. It cannot half-happen — the step either returns
    what it produced (`status: succeeded`/`not_applicable`) or it raised and the runner recorded
    the failure. A `failed`/`error` shape, or a refusal, is a failed step; nothing else is."""
    refused = _refused(result)
    if refused:
        return refused
    if _status(result) in ("succeeded", "not_applicable", "recorded"):
        return Verdict(SUCCEEDED)
    return Verdict(FAILED, _reason(result) or "the step produced nothing")


def accepted(result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """`acceptance` settled check outcome (AA-G, LLD §6.2): SUCCEEDED on met / no_items /
    label-advisory, AWAITING while the check runs, FAILED for not_run after retries."""
    refused = _refused(result)
    if refused:
        return refused
    st = _status(result)
    if st in ("awaiting", "started", "queued", "running"):
        return Verdict(AWAITING)
    if result.get("advisory") and st == "succeeded":
        return Verdict(SUCCEEDED)
    v = str(result.get("verdict") or "").strip().lower()
    if v in ("met", "no_items"):
        return Verdict(SUCCEEDED)
    if v == "not_run" or st in DID_NOT_SHIP:
        return Verdict(FAILED, _reason(result) or str(result.get("why") or "acceptance check did not run"))
    return Verdict(SUCCEEDED if st == "succeeded" else AWAITING)


#: Every capability in the catalogue, and how to tell whether its work happened. A capability
#: missing from here fails `test_every_capability_has_an_outcome_verdict`.
VERDICTS: dict[str, Callable[[Mapping[str, Any], Mapping[str, Any]], Verdict]] = {
    "acceptance": awaited_work,
    "research": awaited_work,
    "meeting": awaited_work,
    "build": awaited_work,
    "architecture": awaited_work,
    "preview": awaited_work,
    "plrr": awaited_work,
    "more_tests": awaited_work,
    "deploy": awaited_work,
    "redeploy": awaited_work,
    "config_deploy": awaited_work,
    "promote_config": awaited_work,
    "rollback_config": awaited_work,
    "retry_build": awaited_work,
    "spec_review": answered_gate,
    "ux_review": answered_gate,
    "release_approval": answered_gate,
    "security_review": answered_gate,
    "review": observed,
    "test": observed,
    "monitor": observed,
    "report": written,
    "document": written,
    "notify": notified,
    "video_edit": commissions_nothing,
    "social_publish": commissions_nothing,
    "smoke_test": smoke_test,
    "contract_test": contract_test,
    "github_comment": github_comment,
    "fix_pr": fix_pr,
    "wait_for_ci": awaited_work,
    # Merge: waits on the build's merge (the runner's merge await), then succeeds.
    "merge": awaited_work,
    "teardown_preview": finished_tool,
    "cost_check": finished_tool,
    "security_scan": awaited_work,
    "security_panel": awaited_work,
    "security_decide": answered_gate,
    "security_fix": awaited_work,
    "security_rereview": observed,
    "security_report": written,
    "investigate_incident": investigated,
    "verify_recovery": awaited_work,
    "incident_report": incident_reported,
    "monitoring_pack": packed,
    "scan_business_rules": scanned,
    "rules_review": answered_gate,
    # Regulatory trace (knowledge/regulatory_trace.py) and its person-approved review gate.
    "trace_regulation": role_agent,
    "regulatory_trace_review": answered_gate,
    # banking_regulatory_compliance's thin role-agent steps
    # (knowledge/banking_regulatory_pipeline.py).
    "clause_intake": role_agent,
    "compliance_assessment": role_agent,
    "compliance_orchestration": role_agent,
    "lane_confirmation": role_agent,
    "remediation_package": role_agent,
    "compliance_closure": role_agent,
    # aml_alert_investigation's role-agent steps (knowledge/aml_alert_pipeline.py).
    "aml_network_mapping": role_agent,
    # rulebook_extraction's role-agent step (knowledge/rulebook_extract.py).
    "extract_rulebook_rules": role_agent,
    "aml_analysis": role_agent,
    "sar_narrative": role_agent,
    # dq_incident_rca's stages (knowledge/dq_incident_pipeline.py).
    **{key: role_agent for key in (
        "dq_monitoring", "dq_context_enrichment", "dq_historical_pattern", "dq_rca",
        "dq_orchestration", "dq_lane", "dq_rule_drafting", "dq_remediation_package",
        "dq_remediation_fix", "dq_incident_closure", "dq_escalation", "dq_monitor_intake")},
    # Operation Vigil (vigil/capabilities.py): BOSS's own code on the run folder. A step returns
    # what it did (succeeded, or not_applicable for a run started without a task) or raises; a
    # region that cannot be collected is recorded as such inside a succeeded step, by design.
    **{key: role_agent for key in (
        "vigil.scope", "vigil.collect_region", "vigil.fan_in", "vigil.validate", "vigil.impact",
        "vigil.render", "vigil.publish", "vigil.root_cause", "vigil.learn",
        "vigil.demo_load")},
}


#: What each tool-backed capability's tool REALLY returns when the work did not happen, with
#: where it comes from. Not a generic `{"status": "failed"}`: the point is that a shape a real
#: tool produces is judged a failure. `test_a_recorded_failure_shape_is_what_the_tool_returns`
#: proves each one against the tool itself.
FAILURE_SHAPES: dict[str, tuple[dict[str, Any], ...]] = {
    # tools/builtin.py http_probe: an HTTP error status, and an exception caught as a RESULT.
    "smoke_test": (
        {"url": "http://127.0.0.1:9/", "status": 503, "ms": 3, "body_excerpt": "down"},
        {"url": "http://127.0.0.1:9/", "status": None, "ms": 1,
         "error": "URLError: <urlopen error [Errno 61] Connection refused>"},
        # SSRF / invalid-URL refusal.
        {"ok": False, "error": "refused: 169.254.169.254 is a metadata or link-local address; a "
                               "contract test never sends there."},
    ),
    # tools/builtin.py contract_test: cases that cannot be run as written; a run where a case
    # failed (the tool ran, `ok` is True, the contract did not hold); permission/SSRF refusal.
    "contract_test": (
        {"ok": False, "error": "cases must be a non-empty list of case objects."},
        {"ok": True, "total": 1, "passed": 0, "failed": 1,
         "cases": [{"name": "health", "method": "GET", "url": "http://127.0.0.1:9/healthz",
                    "status": 503, "ms": 2, "ok": False,
                    "failures": ["answered 503, expected 200"], "error": None,
                    "body_excerpt": "down"}],
         "results_table": "| Case | Request | Status | Time | Result |",
         "failed_cases": ["health"]},
        {"ok": False, "error": "Not allowed to contract test: mutating methods need "
                               "observability:manage."},
    ),
    # tools/github_tools.py github_comment: no repository bound to the project.
    "github_comment": (
        {"ok": False, "error": "this project has no GitHub repository bound. Connect one under "
                               "Repositories, then retry.", "code": "no_repository"},
    ),
    # tools/github_tools.py github_open_fix_pr: no repository bound to the project.
    "fix_pr": (
        {"ok": False, "error": "this project has no GitHub repository bound. Connect one under "
                               "Repositories, then retry.", "code": "no_repository"},
    ),
    # tools/builtin.py stop_preview: an unknown preview, or the service raising.
    "teardown_preview": ({"ok": False, "error": "no preview prv_missing"},),
    # delivery_pipeline.deploy_build: a refusal is `status: failed` with a `reason` — not an
    # `error`, which is why `_reason` reads both. (A policy block, `status: blocked`, reaches
    # the step as the deployment run's own status and is covered by the awaited cases.)
    "deploy": ({"status": "failed", "reason": "no such run in this project: crun_missing"},),
    # tools/builtin.py redeploy: nothing to re-ship.
    "redeploy": ({"ok": False, "run_id": "crun_missing", "outcome": "no_action: never deployed",
                  "reason": "operator asked BOSS to retry the deployment"},),
    # tools/builtin.py retry_code_task: an unknown run.
    "retry_build": ({"ok": False, "error": "no code task run crun_missing"},),
    # tools/builtin.py get_costs: it reads the spend ledger and has no refusal to return; the
    # only way it fails is by RAISING, which the runner records like any other raise.
    "cost_check": (),
}


def judge(key: str, result: Mapping[str, Any], inputs: Mapping[str, Any]) -> Verdict:
    """The verdict for capability `key`. Raises KeyError for a capability with none — which is
    a defect the catalogue test exists to catch before it ships, never something to default.

    A DIRECT CHANGE THAT ENDED ENDS EVERY STEP AFTER IT (`direct_change_ended`, the runner's
    _direct_change_ended): its change merged or closed, so the step has nothing to do and says
    so. That is the run finishing, whatever the capability's own proof of work would be —
    Idea Wall's Report step asked for a written record's id there and dead-lettered the run
    of a merged, working change ("Build · failed", laptop first run 2027-01-02)."""
    verdict = VERDICTS[key]
    if result.get("direct_change_ended") is True and _status(result) == "not_applicable":
        return Verdict(SUCCEEDED)
    return verdict(result, inputs or {})


def apply(key: str, result: dict[str, Any], inputs: Mapping[str, Any]) -> dict[str, Any]:
    """The step's output, rewritten to say what the verdict says.

    A FAILED verdict becomes `status: failed` with the reason in `error`, which the runner
    already records as a failed step — so the runner has one way to fail, whatever the tool's
    dialect. Declared outputs the verdict read out of the tool's shape are added; nothing the
    tool returned is removed, because it is the evidence.
    """
    verdict = judge(key, result, inputs)
    out = dict(result)
    for name, value in verdict.produced.items():
        out.setdefault(name, value)
    out["verdict"] = verdict.outcome
    if verdict.outcome == FAILED:
        out["status"] = "failed"
        out["error"] = verdict.reason or out.get("error") or "the work did not happen"
    return out


__all__ = [
    "AWAITING", "DID_NOT_SHIP", "FAILED", "FAILURE_SHAPES", "SUCCEEDED",
    "VERDICTS", "Verdict", "apply", "judge",
]
