"""WHERE THE ACCEPTANCE STEP GOES (AA-L, BOSSAPP-1227; boss-acceptance-agent-lld.md §6.4).

The Acceptance Agent checks delivered work against the ticket, brief and PRD. It is only worth
its run when there is something to check, so it goes AFTER a step that builds the work or puts
it somewhere it can be used (a code task, a preview, a deploy), and BEFORE the report and the
release a person signs, so they read the verdict first.

One module decides it, for every door that places the step:

  * the catalogue (workflow_catalogue._acceptance_in_standards): each standard in PLACEMENT
    gets the step at import, so a card, the Studio and the seeded version all show it;
  * the project upgrade (workflow_catalogue.upgrade_seeded): an UNEDITED seeded copy takes the
    new standard by itself (workflow_standards.record_shipped) and the upgrade is recorded;
    an edited one is offered it, never overwritten;
  * the suggestion (`suggest`): an edited standard, or a workflow the team wrote itself, that
    builds or deploys and has no Acceptance step is offered one, with the spec it would become,
    by the editor's check and by the pre-check. One click applies it; Save publishes it;
  * the order rule (`misplaced`): an Acceptance step with nothing upstream that builds or
    deploys has nothing to check, and the pre-check says so.

`BOSS_ACCEPTANCE_STEP=off` keeps the catalogue and the upgrade as they were (§11.5).
"""
from __future__ import annotations

import copy
import os
from typing import Any, Iterable, Mapping, Optional

CAPABILITY = "acceptance"
STEP_ID = "acceptance"
AGENT = "acceptance_agent"
TITLE = "Acceptance"
#: The flag that keeps the step out of the catalogue and the upgrade (LLD §11.5). Default on.
FLAG = "BOSS_ACCEPTANCE_STEP"
#: The receipt an automatic upgrade of a seeded copy is recorded under (LLD §11.2).
RECEIPT_PREFIX = "workflow-upgrade:acceptance:"
SUGGESTION_ID = "add_acceptance"

#: What an upstream step must make for the Acceptance step to have something to check.
CODE_FIELD = "code_task_run_id"
DEPLOY_FIELDS = ("deployed_url", "preview_url")

#: Where each standard takes the step (LLD §6.4). `after`: the step it follows, in front of
#: everything that used to follow it, so it runs before the pass-2 split, the report and the
#: release. Two-pass standards place it after their last pass-1 finishing step (preview, or
#: readiness), so More tests never races a send-back on the same branch. `inputs`: bindings on
#: top of the run, preview and deploy ones `bindings_for` derives from what is upstream.
PLACEMENT: dict[str, dict[str, Any]] = {
    "standard_product_delivery": {"after": "plrr"},
    "minor_feature": {"after": "preview"},
    "major_feature": {"after": "preview"},
    # The bug's repro and expected result are the contract (contract.prose_input reads a bug).
    "fast_fix": {"after": "preview"},
    # Users are failing now: a short check, on the tree as built (auto reads it statically
    # unless it is runnable), before the person approves the release.
    "incident_response": {"after": "ci", "inputs": {"budget_minutes": 5, "on_not_met": "label"}},
    "backend_service_setup": {"after": "preview"},
    "data_migration": {"after": "preview"},
    "third_party_integration": {"after": "preview"},
    "compliance_release": {"after": "preview"},
    "ux_certification": {"after": "preview"},
    "security_hardening": {"after": "preview"},
    "deprecation_sunset": {"after": "preview"},
    # API ONBOARDING (Onboard a config file): the tenant's onboarding checklist, checked against
    # STAGING once its contract tests pass, before production is promoted behind a person.
    "onboard_config_file": {"after": "contract_tests",
                            "inputs": {"mode": "environment"}},
}

#: Standards deliberately left without it (§6.4): they produce a document, a scan or a
#: judgement, not delivered work to run. Listed so a new standard is a decision, not a gap
#: (`test_acceptance_placed_in_each_standard_workflow`).
NOT_PLACED: frozenset[str] = frozenset({
    "research_led_discovery", "security_review", "business_rules_scan", "rulebook_extraction",
    "regulatory_trace", "kg_investigation_pipeline", "banking_regulatory_compliance",
    "aml_alert_investigation", "dq_incident_rca", "dq_incident_escalation", "dq_monitor_intake",
    # A first version fast: Easy Mode's panel and preview are its check; Incremental Build's
    # increments each deploy, and its report reads them all.
    "easy_mode_mvp", "incremental_build",
})


def step_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Whether the standards carry the step (`BOSS_ACCEPTANCE_STEP`, default on)."""
    value = str((environ if environ is not None else os.environ).get(FLAG, "on")).strip().lower()
    return value not in ("off", "0", "false", "no")


# ── reading a spec ──────────────────────────────────────────────────────────────────────────

def _cap(step: Mapping[str, Any]) -> str:
    if step.get("kind", "capability") != "capability":
        return ""
    binding = step.get("binding")
    return str(binding.get("capability") or "") if isinstance(binding, Mapping) else ""


def _steps(spec_or_steps: Any) -> list[dict[str, Any]]:
    steps = spec_or_steps.get("steps") if isinstance(spec_or_steps, Mapping) else spec_or_steps
    return [s for s in steps or [] if isinstance(s, dict) and s.get("id")]


def _targets(step: Mapping[str, Any]) -> list[str]:
    from .. import workflows

    return workflows._targets(dict(step))  # noqa: SLF001 — the runtime's own edges


def _produces(step: Mapping[str, Any]) -> tuple[str, ...]:
    from ..workflow_capabilities import CAPABILITIES

    cap = CAPABILITIES.get(_cap(step))
    return tuple(cap.produces) if cap is not None else ()


def has_acceptance(spec_or_steps: Any) -> bool:
    return any(_cap(s) == CAPABILITY for s in _steps(spec_or_steps))


def ancestors(spec_or_steps: Any, step_id: str) -> list[str]:
    """Every step a run can pass through before `step_id`, nearest first (reverse BFS)."""
    steps = _steps(spec_or_steps)
    parents: dict[str, list[str]] = {}
    for s in steps:
        for t in _targets(s):
            parents.setdefault(t, []).append(str(s["id"]))
    out: list[str] = []
    queue = list(parents.get(step_id, []))
    while queue:
        sid = queue.pop(0)
        if sid in out or sid == step_id:
            continue
        out.append(sid)
        queue.extend(parents.get(sid, []))
    return out


def _upstream_maker(steps: list[dict[str, Any]], step_id: str, fields: Iterable[str],
                    *, include_self: bool = False) -> Optional[tuple[str, str]]:
    """(step id, field) of the nearest step at or before `step_id` that makes one of `fields`."""
    by_id = {str(s["id"]): s for s in steps}
    order = ([step_id] if include_self else []) + ancestors(steps, step_id)
    for sid in order:
        made = _produces(by_id.get(sid) or {})
        for f in fields:
            if f in made:
                return sid, f
    return None


def misplaced(spec_or_steps: Any) -> list[str]:
    """Acceptance steps with nothing upstream that builds or deploys: nothing to check."""
    steps = _steps(spec_or_steps)
    return [str(s["id"]) for s in steps if _cap(s) == CAPABILITY
            and _upstream_maker(steps, str(s["id"]), (CODE_FIELD, *DEPLOY_FIELDS)) is None]


# ── building and placing the step ───────────────────────────────────────────────────────────

def _free_id(steps: list[dict[str, Any]], wanted: str = STEP_ID) -> str:
    taken = {str(s["id"]) for s in steps}
    if wanted not in taken:
        return wanted
    n = 2
    while f"{wanted}_{n}" in taken:
        n += 1
    return f"{wanted}_{n}"


#: WHAT BOSS PUTS IN, BOSS KEEPS OUT OF THE WAY: every step BOSS places itself (a standard, the
#: upgrade, the suggestion) runs the LEAN profile — it labels and files the gaps and never waits
#: on a person. The project's default profile (balanced) would park every stock run on a
#: decision card. A workflow's author who wants Ask or Block picks it in the editor.
STOCK_INPUTS: dict[str, Any] = {"profile": "lean"}


def bindings_for(steps: list[dict[str, Any]], anchor: str, *,
                 extra: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """The step's input bindings at a place whose nearest upstream step is `anchor`: the build it
    checks, and the running app (a deploy or a preview) it exercises, from the steps that make
    them. A deploy upstream makes it an environment check unless the placement says otherwise."""
    inputs: dict[str, Any] = {}
    code = _upstream_maker(steps, anchor, (CODE_FIELD,), include_self=True)
    if code:
        inputs["run_id"] = {"from_step": code[0], "field": code[1]}
    deployed = _upstream_maker(steps, anchor, ("deployed_url",), include_self=True)
    if deployed:
        inputs["deployed_url"] = {"from_step": deployed[0], "field": "deployed_url"}
        by_id = {str(s["id"]): s for s in steps}
        if "deployment_id" in _produces(by_id.get(deployed[0]) or {}):
            inputs["deployment_id"] = {"from_step": deployed[0], "field": "deployment_id"}
        inputs["mode"] = "environment"
    else:
        preview = _upstream_maker(steps, anchor, ("preview_url",), include_self=True)
        if preview:
            inputs["preview_url"] = {"from_step": preview[0], "field": "preview_url"}
    inputs.update(STOCK_INPUTS)
    inputs.update(dict(extra or {}))
    return inputs


def new_step(step_id: str = STEP_ID, inputs: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """An Acceptance step as the catalogue writes one: its role agent as a SOFT default
    (workflow_catalogue.DEFAULT_STEP_AGENTS: a deleted agent hands the step back to Auto)."""
    return {"id": step_id, "kind": "capability", "title": TITLE,
            "binding": {"capability": CAPABILITY, "inputs": dict(inputs or {})},
            "next": [], "captain": AGENT, "default_captain": AGENT}


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value else []
    return [str(v) for v in value or []]


def insert_after(steps: list[dict[str, Any]], anchor: str,
                 step: dict[str, Any]) -> list[dict[str, Any]]:
    """`step` between `anchor` and everything `anchor` led to on success. The anchor's error
    path stays its own: a failed build does not go through an acceptance check."""
    out = copy.deepcopy(steps)
    index = next(i for i, s in enumerate(out) if str(s["id"]) == anchor)
    head = out[index]
    placed = copy.deepcopy(step)
    placed["next"] = _as_list(head.get("next"))
    head["next"] = [placed["id"]]
    out.insert(index + 1, placed)
    return out


def insert_before(steps: list[dict[str, Any]], target: str,
                  step: dict[str, Any]) -> list[dict[str, Any]]:
    """`step` in front of `target`: every success edge into `target` (a next, a branch of a
    parallel, either arm of a condition) leads to `step` instead, and `step` leads to `target`.
    An error path into `target` is left alone: a failure is reported, not checked."""
    out = copy.deepcopy(steps)
    sid = str(step["id"])
    for s in out:
        if isinstance(s.get("next"), (list, str)) and target in _as_list(s.get("next")):
            s["next"] = [sid if n == target else n for n in _as_list(s.get("next"))]
        if s.get("kind") == "condition":
            for arm in ("on_true", "on_false"):
                if s.get(arm) == target:
                    s[arm] = sid
        if s.get("kind") == "parallel":
            s["branches"] = [sid if b == target else b for b in s.get("branches") or []]
    placed = copy.deepcopy(step)
    placed["next"] = [target]
    index = next(i for i, s in enumerate(out) if str(s["id"]) == target)
    out.insert(index, placed)
    return out


def place(workflow_key: str, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The standard's steps with its Acceptance step (PLACEMENT), or unchanged: a key not in
    PLACEMENT, one already carrying the step, or one whose anchor is not there."""
    rule = PLACEMENT.get(str(workflow_key or ""))
    if rule is None or has_acceptance(steps):
        return steps
    anchor = rule["after"]
    if not any(str(s["id"]) == anchor for s in _steps(steps)):
        return steps
    step = new_step(_free_id(_steps(steps)),
                    bindings_for(_steps(steps), anchor, extra=rule.get("inputs")))
    return insert_after(steps, anchor, step)


# ── the suggestion ──────────────────────────────────────────────────────────────────────────

#: Steps the verdict should be read before: the report, a person's release sign-off, a promote
#: to production, a deploy, a merge.
_BEFORE = ("report", "release_approval", "promote_config", "deploy", "merge")


def _label(steps: list[dict[str, Any]], step_id: str) -> str:
    from ..workflow_capabilities import CAPABILITIES

    by_id = {str(s["id"]): s for s in steps}
    s = by_id.get(step_id) or {}
    if isinstance(s.get("title"), str) and s["title"].strip():
        return s["title"].strip()
    cap = CAPABILITIES.get(_cap(s))
    return cap.label if cap is not None else step_id


def _where(spec: Mapping[str, Any], workflow_key: Optional[str]) -> Optional[dict[str, str]]:
    """{"after": id} or {"before": id}: where the step belongs in this spec, or None."""
    steps = _steps(spec)
    ids = [str(s["id"]) for s in steps]
    rule = PLACEMENT.get(str(workflow_key or ""))
    if rule and rule["after"] in ids:
        return {"after": rule["after"]}
    makers = [str(s["id"]) for s in steps if set(_produces(s)) & {CODE_FIELD, *DEPLOY_FIELDS}]
    if not makers:
        return None
    deployers = [str(s["id"]) for s in steps if "deployed_url" in _produces(s)]
    # Against what runs where it can be used, when there is one: before the first sign-off,
    # promote or report AFTER the first deploy (API onboarding: staging, then the person).
    for first in ([deployers[0]] if deployers else []) + [makers[0]]:
        for s in steps:
            if _cap(s) in _BEFORE and first in ancestors(steps, str(s["id"])):
                return {"before": str(s["id"])}
    return {"after": makers[-1]}


def suggest(spec: Mapping[str, Any], *, workflow_key: Optional[str] = None
            ) -> Optional[dict[str, Any]]:
    """The "Add acceptance" suggestion for a workflow that builds or deploys and has no
    Acceptance step, with the spec it would become — or None.

    {"id": "add_acceptance", "title", "tip", "after"|"before", "step_id", "spec"}"""
    if not isinstance(spec, Mapping) or has_acceptance(spec):
        return None
    steps = _steps(spec)
    where = _where(spec, workflow_key)
    if where is None:
        return None
    sid = _free_id(steps)
    rule = PLACEMENT.get(str(workflow_key or ""))
    extra = rule.get("inputs") if rule and where.get("after") == rule["after"] else None
    if "after" in where:
        anchor = where["after"]
        step = new_step(sid, bindings_for(steps, anchor, extra=extra))
        new_steps = insert_after(steps, anchor, step)
        title = f"Add Acceptance after {_label(steps, anchor)}"
    else:
        target = where["before"]
        parents = ancestors(steps, target)
        anchor = parents[0] if parents else target
        step = new_step(sid, bindings_for(steps, anchor, extra=extra))
        new_steps = insert_before(steps, target, step)
        title = f"Add Acceptance before {_label(steps, target)}"
    out = {**copy.deepcopy(dict(spec)), "steps": new_steps}
    if spec.get("entry_step") and "before" in where and spec["entry_step"] == where["before"]:
        out["entry_step"] = sid
    return {"id": SUGGESTION_ID, "title": title,
            "tip": ("An agent runs what this workflow delivers and checks every item of the "
                    "ticket, brief and PRD, so the gaps are found here, not after release."),
            **where, "step_id": sid, "spec": out}


__all__ = [
    "AGENT", "CAPABILITY", "FLAG", "NOT_PLACED", "PLACEMENT", "RECEIPT_PREFIX", "STEP_ID",
    "SUGGESTION_ID", "ancestors", "bindings_for", "has_acceptance", "insert_after",
    "insert_before", "misplaced", "new_step", "place", "step_enabled", "suggest",
]
