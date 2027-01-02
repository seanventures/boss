"""What a person can do with a decision, decided once, here.

THE SAME FOUR BUTTONS ON EVERY CARD WAS THE BUG.

The Approvals screen gave every pending card Approve, Reject, Escalate and Request changes,
whatever the card was. On boss-1 the queue held three pending decisions: a PR review, a
`budget_denied` and a `model_capacity_denied`. For the last two, Approve recorded a decision
nothing reads ("this type has no automated follow-on") and Reject did the same in red — the
step they came from had already failed and would not resume either way. The real fix
(raise the budget, add model credit) was mentioned nowhere. Escalate posted an action the
server did not accept, so it always failed. And "Request changes" on a workflow gate parked
the decision in `revision_requested`, which the workflow runner never reads, so the run
waited for ever.

The engine already decides once which actions a RUN offers; this is the same contract for
decisions. The console renders `actions` and nothing else, and `DecisionService.transition`
refuses an action that is not in the list — so a button that cannot work is never drawn, and
a caller that bypasses the console (MCP, the chat agent, curl) gets the same answer, with
what to do instead.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

# WHAT EVERY DECISION BOSS RAISES IS, DECIDED HERE AND CHECKED AGAINST THE CODE THAT RAISES IT.
#
# The first version of this contract recognised three refusal reasons by name and called
# everything else `general`. Review found that the refusals BOSS actually raises most were
# not among them: a Factory build that hit a rate limit writes
# `restore_model_capacity_or_raise_budget` / `model_capacity_exhausted`, the budget governor's
# tier-2 freeze writes `raise_cap_or_wait_for_headroom` / `budget_tier2_frozen`, and the
# autoscaler writes `increase_budget_or_defer_work`. All of them fell through to `general`,
# were ranked first in the Command Center as gates, and offered Approve, "Carries out what
# this card proposes", on a card nothing acts on. A list of names is only as good as the last
# person who remembered to extend it, so
# engine/tests/test_every_decision_boss_raises_has_its_buttons_decided.py walks every place in
# engine/ and apps/ that creates a decision and fails when the action it writes is not
# classified below.

#: Refusals: BOSS declined to spend (budget) or could not (model capacity). They are notices,
#: not questions. The work has already stopped or been deferred, and approving or rejecting
#: the card changes nothing about it. Keyed by the recommendation action OR the reason code a
#: producer writes; the value names the guidance family in `_REFUSAL_GUIDANCE`.
REFUSALS: dict[str, str] = {
    # typed_decision_spend: the reason doubles as the action.
    "budget_denied": "budget",
    "budget_deferred": "budget",
    "model_capacity_denied": "capacity",
    # budget.BudgetService: a reservation over the cap.
    "increase_budget_or_defer": "budget",
    "increase_allocation_or_defer": "budget",
    # budget.BudgetService: past freeze_tier2_pct, high-risk work is refused.
    "raise_cap_or_wait_for_headroom": "tier2_frozen",
    "budget_tier2_frozen": "tier2_frozen",
    # governed_code_task_service and deadletters: a build or a job ran out of model capacity
    # or credit. On a real install this is the refusal BOSS raises most often.
    "restore_model_capacity_or_raise_budget": "capacity",
    "model_capacity_exhausted": "capacity",
    # governed_code_task_service: egress or git refused the clone with a rules 403.
    # The build already stopped and is not retried; approving the card changes nothing.
    "allow_repository_or_change_clone_target": "rules_forbidden",
    "rules_forbidden": "rules_forbidden",
    # resource_plane autoscaler: the budget state stopped BOSS adding workers.
    "increase_budget_or_defer_work": "autoscale",
    "approve_budget_increase_or_accept_degraded_mode": "autoscale",
    # jobs: the budget state deferred a job; it is re-queued and runs later by itself.
    "review_budget_policy": "deferred",
    "budget_state_deferred_job": "deferred",
    # confluence_publish: an approved page did not land (the write is never re-sent blindly).
    "confluence_publish_failed": "confluence",
}
#: Kept under their old names; both now cover every refusal, by action or by reason.
REFUSAL_REASONS = frozenset(REFUSALS)
REFUSAL_ACTIONS = REFUSAL_REASONS

#: Approving CARRIES THESE OUT: DecisionService._handle_approved_follow_on acts on each one.
#: The enforcing test reads that function and fails when this set and it disagree.
CARRIED_OUT_ON_APPROVAL = frozenset({
    "execute_agent_tool",
    # Retry once set (checks_failing.wait_for_person): the build's gates run again.
    "retry_when_secret_set",
    # Fix these (change_recheck): the follow-up for a re-check's findings starts.
    "start_recheck_followup",
    # A P0 waive (finding_overrides): the named approver's approval waives the finding.
    "waive_finding",
    "resume_agent_run",
    "resume_code_task",
    "review_plan_draft",
    "github.community.dispatch_plan",
    "github.community.merge_authorization",
    "review_pull_request",
    "review_deployment",
    "review_infra_provisioning",
    "self_improvement.begin_canary",
    "self_improvement.rollout",
    "role.autonomy_change",
    # Approving a planned stack deployment approves its ChangeSet and queues the apply.
    "deploy_stack",
    # Approving a planned host deployment approves its ChangeSet and queues the apply.
    "deploy_host",
    # Approving a held destroy/restore of a provisioned resource queues its leased
    # `infra.operation` job (platform/operations.on_decision_approved).
    "infra_operation",
    # Approving a change's branch sync (pull the base in, or restack after a squash merge) runs
    # it through the repo-host seam (change_sync.on_decision_approved); a real conflict refuses
    # and the decision stays pending (BOSSAPP-996).
    "change_sync_branch",
    # Approving an architecture records it on its review; the waiting step then succeeds and
    # every later build receives the approved document (architecture_docs.on_decision_answered).
    "review_architecture",
    # Approving a multi-repo change set pins its head SHAs and merges the whole set
    # (multirepo/change_sets.on_decision); a later push re-asks.
    "approve_change_set",
    # Approving a reconciliation settles the call's receipt (replaying a reply it holds, or
    # failing it) and puts the stopped step back in the queue
    # (typed_decision_spend.on_reconciliation_approved).
    "architecture_reconciliation",
    "typed_decision_reconciliation",
    # Approving a BOSS self-fix issues its signed, single-use install ticket for the host
    # self-installer (services/self_fix_install.on_approved).
    "self_fix.install",
    # Approving an agent-drafted skill writes that draft enabled. Until then it is not usable.
    "activate_authored_skill",
    # Approving a reflection's instruction proposal adds exactly that document to the agent, as
    # the approving person (reflection.apply_prompt_diff, BOSSAPP-888).
    "apply_agent_prompt_diff",
    # Approving an agent's (or the maintainer's) wiki change writes exactly that page onto the
    # revision it was proposed against (wiki.apply_for_decision, BOSSAPP-891).
    "apply_wiki_patch",
    # Approving an agent's Confluence page writes exactly that page, as a versioned update
    # (confluence_publish.apply_for_decision, BOSSAPP-1384).
    "apply_confluence_publish",
    # Approving a "Tool changed" card clears the MCP tool's quarantine and accepts the new
    # definition (mcp_registry.accept_tool_change); rejecting turns it Off (BOSSAPP-818).
    "review_tool_change",
    # Approving the removal of installed self-fixes issues the signed `remove` / `remove_all`
    # ticket (services/self_fix_install.on_remove_approved).
    "self_fix.remove",
    # Approving a work item's review/approval stage raises the next stage, or completes the item
    # and wakes what it blocked (execution_policy.on_stage_answered, BOSSAPP-831).
    "execution_stage",
    # Answering a typed question records the typed answer, makes the accepted task suggestions
    # work items and resumes the agent that asked (typed_forms.on_answered, BOSSAPP-832).
    "answer_form",
    # Answering one of a kernel run's interrupts (AP-P2, services/interrupts.on_answered): when
    # it was the last the run waited on, the run resumes with every answer, matched by id.
    "resume_interrupt",
    # Approving a production promotion of an agent version points prod at exactly that version
    # (AP-P3, agent_deployments.on_promotion_answered); runs in flight keep theirs.
    "promote_agent_deployment",
    # Approving an agent's tool request gives its role exactly the tools on the Grant card,
    # tier-capped and pinned to their schema hash (tool_access_requests.on_approved, BOSSAPP-848).
    "grant_tool_access",
    # Choosing one of a decision's options runs exactly that option's signed effects on the
    # work-item graph, skipping any target that changed since (decision_options, BOSSAPP-879).
    "choose_option",
    # An agent's proposed hire: approving creates exactly the drafted agent through the console's
    # own create door (agent_requests.on_hire_approved, BOSSAPP-884).
    "role.hire",
    # An agent's budget override for one build: approving lets that build lineage spend up to the
    # cap plus the amount, and resumes a build the cap stopped (agent_requests, BOSSAPP-884).
    "budget.override",
    # Approving an agent's proposed secret writes the value the person typed on the card
    # through put_secret and binds it (secret_proposals.on_approved, BOSSAPP-871).
    "store_proposed_secret",
    # TICKET SYSTEMS (ticket_sync.on_card_answered, BOSSAPP-1047 B2): "Start it" imports a ticket
    # carrying the pick-up label and starts its build; "Include it" gives a running build the
    # ticket's changed acceptance criteria.
    "ticket_pickup",
    "ticket_changed_mid_run",
    # EVERY FAILURE HAS AN OWNER (failure_owner.on_answered): "Done — retry" runs each failure on
    # the card again as the person; "Leave it" ends BOSS's ownership, saying who decided.
    "failure_owner.retry",
    # A build's delivery workflow did not start (code_task_service.start_delivery_workflow):
    # approving starts it now, adopting the running build (attach_delivery_workflow).
    "start_delivery_workflow",
    # THE INFRA AGENT'S CARDS (BOSSAPP-1157). Approving a tier-3 storage deletion runs exactly
    # the dry run's plan (storage_cleanup.on_delete_decision); approving a proposed retention
    # rule writes it (storage_incidents.on_rule_decision). They were KINDS but not classified,
    # so Approve said "BOSS starts nothing" and an approved card offered "Mark executed".
    "storage_delete",
    "storage_rule",
    # A WORKFLOW BOSS DESIGNED (workflow_design_review, BOSSAPP-1572): approving publishes the
    # draft into the library once, with its provenance; only a person may (require_a_person).
    "approve_designed_workflow",
    # A Pace / daily-cap change an operator agent proposed (propose_pace_change, BOSSAPP-777):
    # approving sets the project's daily cap and/or Pace and releases its budget holds
    # (DecisionService._handle_approved_follow_on).
    "update_pace_or_daily_cap",
})

#: "Request changes" DOES SOMETHING ONLY FOR THESE: DecisionService._handle_non_approved_follow_on
#: sends the proposal back with the note. For every other decision `revision_requested` was a
#: status nothing reads and one that could no longer be approved — a pull request sent back
#: that way could never be merged from BOSS again. The enforcing test reads that function too.
REVISE_CONSUMED = frozenset({
    "self_improvement.begin_canary",
    "self_improvement.rollout",
    "role.autonomy_change",
    # The architect writes the next version from the note (architecture_docs.revise_sent_back).
    "review_architecture",
    # "Send back": every PR of the set gets a fix build from the note (change_sets._send_back).
    "approve_change_set",
    # Mender fixes it again from the note, then asks again (self_fix_install.on_revise).
    "self_fix.install",
    # A review stage sent back: the work returns to its worker with the note, or escalates to
    # the responsible person at the stage's max_rounds (execution_policy.on_stage_answered).
    "execution_stage",
    # A build's plan sent back (AR-24): the build designs again from the note, the new plan is
    # checked against its brief, and the person is asked again (plan_coverage.on_plan_sent_back).
    "resume_code_task",
})

#: A workflow decision step (workflows.py) writes this action and no run id. The runner reads
#: the decision's status exactly as it reads a capability gate's, so it is a workflow gate;
#: as `general` it offered "Request changes", which left the run waiting for ever.
#: `review_proposed_rules` is the Scan for business rules workflow's review gate
#: (knowledge/rule_scan.py): the rules themselves are answered one by one in Graph › Rules
#: review; the gate resolves itself when that scan's queue is empty, or a person closes it here.
#: `review_proposed_trace` is the regulatory_trace workflow's review gate (knowledge/
#: regulatory_trace.py): implemented_by and gap findings are answered one by one in Graph ›
#: regulatory trace review; the gate resolves itself once that trace's queue is empty.
WORKFLOW_GATE_ACTIONS = frozenset({
    "resume_workflow", "review_proposed_rules", "review_proposed_trace",
})

#: Approving these RECORDS a go-ahead and starts nothing. Some are read later by the work that
#: asked (an SRE runbook, an assurance reopen, a GitHub effect fenced to an approved decision);
#: most ask a person to do something first. Either way the Approve button must not claim that
#: it carries anything out, so it says what it does.
RECORDED_ON_APPROVAL = frozenset({
    "approve_changeset",
    # The system doctor's capacity changes (capacity_steward): written already decided, in
    # "Decided for you"; the change was made when it was recorded, Approve carries out nothing.
    "capacity_raise",
    "capacity_lower",
    "capacity_reset",
    "approve_initiative_budget",
    "attach_required_evidence",
    "configure_or_enable_infra_provisioning",
    "configure_supported_channel",
    "configure_target_github_and_retry_phase",
    "coordinate_with_surface_owner",
    "create_budget_reservation",
    "design_assumptions",
    # Community's discovery spend (discovery_spend.py) asks a person to reconcile a stage whose
    # paid call may already have been charged — the same shape as typed_decision_reconciliation.
    # Unknown to the console-a stream, which was written on the private tree (integration).
    "discovery_reconciliation",
    "fix_phase_spec_and_retry",
    "github.community.triage_review",
    "investigate_regression",
    "plan_governed_changeset",
    "provide_github_token",
    "provide_openai_api_key",
    "reclassify_or_configure_approved_boundary_adapter",
    "reopen_and_investigate",
    "reserve_budget_before_deployment",
    "reserve_provider_budget",
    "resolve_assurance_case",
    "restore_metric_evaluator",
    "restore_verifier_preconditions",
    "review_commitment",
    "review_cost_anomaly",
    "review_deployment_health",
    "review_entitlement_sources",
    "review_model_spend_and_host_effects_before_retry",
    "review_model_spend_and_receipts_before_retry",
    "review_plane_sync_failure",
    "review_plane_sync_uncertain",
    "review_provider_spend_kill_switch",
    "review_rollback_or_retry",
    "review_stalled_meeting",
    "set_BOSS_INFRA_REAL_PROVISION_ALLOWED",
    "typed_decision_lease_expired",
    "update_deployment_environment_policy",
    "upsert_comms_channel_policy",
    "use_settled_conclusion_or_reopen_with_new_evidence",
    # A paid call whose outcome is unknown (budget, model_gateway, changeset_apply, an
    # interrupted conversation turn): the person reconciles the recorded attempt; BOSS resolves
    # the card itself once the reservation is settled or released (budget._resolve_reconciliation).
    "conversation_reconciliation",
    "reconcile_legacy_model_exposure",
    "reconcile_legacy_provider_exposure",
    "reconcile_provider_changeset",
    "verify_provider_outcome_before_retry",
    # (An expired budget hold with no recorded outcome no longer asks a person: the budget
    # governor settles it at its estimate by policy — budget._settle_unknown_at_estimate. A card
    # raised before that is still answered as a general card and closes itself on the next pass.)
    # A next action an agent-room summary named as a decision (agent_converse): approving records
    # the person's answer on the conversation; nothing is started.
    "decide",
    # A build BOSS started on its own was refused for want of a person's grant (person_wait):
    # the person gives the builder a standing grant; BOSS resumes every paused build by itself.
    "grant_builder_authority",
    # "Review always-on builds before they start" is on (person_wait): approving lets the build
    # start on the project's Captain authority at the next Shepherd tick; rejecting drops it.
    "review_always_on_build",
    # The stuck-work Shepherd found a build no safe move can unblock (stuck_work._raise_card):
    # the card says what a person must do; the build's own page carries the diagnosis.
    "stuck_work_needs_person",
    # A subscription's hourly keep-alive got a rejected login (subscription_keepalive): the
    # owner signs in again; the card records the answer and starts nothing.
    "sign_in_to_subscription_again",
    # An incident acknowledged and then left idle with no safe fix (acked_idle._escalate): the
    # person takes it or closes it on the incident; the card records the answer.
    "incident_needs_owner",
    # A build agent's call parked at the MCP gateway (mcp_gateway, BOSSAPP-814): the answer is
    # read by the call that is waiting on it — approved, the tool runs; declined, the agent is
    # told so. The card itself starts nothing.
    "gateway_tool_call",
    "gateway_ask_person",
    "gateway_request_approval",
    # A deploy host's SSH key no longer matches its pin (host_key_pin, BOSSAPP-1529): the person
    # checks whether the host was rebuilt and re-verifies it in Infra; the card starts nothing.
    "host_key_changed",
    # The quick lane's escalations (quick_lane.limits CI reopen cap, quick_lane.validator
    # unresolved disagreement): the answer is recorded; the run stays escalated and nothing is
    # started on approval (the full workflow is started by a person, not by this card).
    "escalate_full_workflow",
    # The quick lane's validated PR (quick_lane.service): approving records the person's merge
    # decision; BOSS does not merge the PR from this card.
    "merge_pull_request",
    # A self-fix that touches a protected path (self_fix_build._create_protected_pr_decision,
    # BOSSAPP-777): the person reviews the tier-3 PR and merges it by hand; no install ticket.
    "self_fix.review_protected_pr",
})
#: The parked-call cards above: the waiting agent carries the answer out, so an approved one
#: has nothing left to mark executed, and Approve says who acts on it.
PARKED_CALL_ACTIONS = frozenset({
    "gateway_tool_call", "gateway_ask_person", "gateway_request_approval"})
#: Producers that build the action from a provider key (comms: configure_or_enable_slack_…).
RECORDED_ON_APPROVAL_PREFIXES = ("configure_or_enable_",)

#: The project's ONE always-on card (ambient/asks._recommendation): classified by the card's
#: work item and asker (is_ambient_card), carried by ambient/answers.on_answered per entry.
AMBIENT_CARD_ACTIONS = frozenset({"ambient_route", "ambient_card"})

#: Every action BOSS is known to write. The enforcing test fails on a producer outside it.
KNOWN_ACTIONS = (REFUSAL_REASONS | CARRIED_OUT_ON_APPROVAL | WORKFLOW_GATE_ACTIONS
                 | RECORDED_ON_APPROVAL | AMBIENT_CARD_ACTIONS)

KINDS = ("refusal", "deploy_gate", "workflow_gate", "architecture_review", "pull_request",
         "change_set",
         # The Infra Agent's cards (BOSSAPP-1157): a tier-3 storage deletion that carries its rule
         # proposal (S4), and a proposed permanent retention rule (storage_incidents.learn).
         "storage_delete", "storage_rule",
         "general")

#: A decision still awaiting an answer (not yet approved, rejected, executed, expired or
#: withdrawn). THE shared definition of "open": a guard elsewhere that needs to know whether a
#: decision can still be acted on (budget.py's legacy-exposure reconciliation,
#: self_fix_install.py's remove-request dedup) imports this rather than keeping its own
#: ("pending", "delegated") literal — see
#: engine/tests/test_every_surface_agrees_on_what_needs_the_operator.py.
OPEN_STATUSES = frozenset({"pending", "delegated"})
_OPEN = OPEN_STATUSES  # noqa: F841 — short local alias used throughout this module
#: An expired hold-default decision can still be answered: see DecisionService.transition.
_REOPENABLE = frozenset({"expired"})


def _rec(decision: Mapping[str, Any]) -> dict[str, Any]:
    rec = decision.get("recommendation")
    return rec if isinstance(rec, dict) else {}


def _action_of(decision: Mapping[str, Any]) -> str:
    return str(_rec(decision).get("action") or "")


def _reason(decision: Mapping[str, Any]) -> str:
    rec = _rec(decision)
    for key in ("reason_code", "reason"):
        value = rec.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return str(decision.get("reason") or "").strip()


def _refusal_family(decision: Mapping[str, Any]) -> Optional[str]:
    """Which refusal this is, by action first and then by ANY reason the producer wrote.

    Every reason field is consulted, not only the first: the governed build path writes the
    provider's own code (`model_rate_limit`) as `reason_code` and BOSS's (`model_capacity_
    exhausted`) as `reason`, and reading only the first missed it.
    """
    action = _action_of(decision)
    if action in REFUSALS:
        return REFUSALS[action]
    rec = _rec(decision)
    for value in (rec.get("reason_code"), rec.get("reason"), decision.get("reason")):
        if isinstance(value, str) and value.strip() in REFUSALS:
            return REFUSALS[value.strip()]
    return None


def kind_of(decision: Mapping[str, Any]) -> str:
    """Which of KINDS this decision is. Total: anything unrecognised is `general`."""
    rec = _rec(decision)
    action = _action_of(decision)
    if _refusal_family(decision):
        return "refusal"
    if action == "review_architecture":
        # A workflow's own sign-off, but one that can be sent back: checked before the generic
        # workflow gate, which offers no "Request changes" because nothing reads it there.
        return "architecture_review"
    if rec.get("workflow_run_id") or action in WORKFLOW_GATE_ACTIONS:
        if str(rec.get("capability") or "") in {"deploy", "redeploy"}:
            return "deploy_gate"
        return "workflow_gate"
    if action == "review_pull_request":
        return "pull_request"
    if action == "approve_change_set":
        return "change_set"
    if action in ("storage_delete", "storage_rule"):
        return action
    return "general"


def is_ambient_card(decision: Mapping[str, Any]) -> bool:
    """An autonomous agent's Needs-you card (ambient/board.needs_you): its recommendation names
    the work item and who asked. Its `action` is the asker's own (a squad's proposed action,
    "ambient_route", "incident_squad.mitigate"); whatever it is, the answer is carried to the
    item's owner by ambient/answers.on_answered — approve, reject and request changes alike."""
    rec = _rec(decision)
    return bool(rec.get("work_item_id") and rec.get("asked_by"))


def carries_out_on_approval(decision: Mapping[str, Any]) -> bool:
    """True when approving makes BOSS do something itself, not only record the answer."""
    return _action_of(decision) in CARRIED_OUT_ON_APPROVAL or is_ambient_card(decision)


def is_local_review(decision: Mapping[str, Any]) -> bool:
    """A LOCAL change's review decision (BOSSAPP-948): "Request changes" starts the fix round on
    the change's own branch (local_review.on_review_sent_back), so for it the note is read. A
    GitHub pull request's review is not: changing it is a new build, started from Factory."""
    from .local_repo_host import is_local_pr_url

    return (_action_of(decision) == "review_pull_request"
            and is_local_pr_url(_rec(decision).get("pull_request_url")))


def is_prd_publish(decision: Mapping[str, Any]) -> bool:
    """A PRD publish card (meeting_service._finalize_meeting): Request changes revises the PRD
    from the person's note and opens a new PRD publish decision for approval."""
    return (_action_of(decision) == "execute_agent_tool"
            and _rec(decision).get("tool") == "publish_document")


def consumes_revision(decision: Mapping[str, Any]) -> bool:
    """True when something reads `revision_requested` for this decision and acts on the note."""
    return (_action_of(decision) in REVISE_CONSUMED or is_ambient_card(decision)
            or is_local_review(decision) or is_prd_publish(decision))


def _action(action: str, label: str, tone: str, effect: str,
            needs: Optional[str] = None) -> dict[str, Any]:
    return {"action": action, "label": label, "tone": tone, "effect": effect, "needs": needs}


# An incident fix raises two cards. This sentence is the order on both: the release is what
# ships, and the pull request is merged only after recovery is verified.
_RELEASE_THEN_MERGE = (
    "Approve the release first — that is what ships. "
    "Merge the pull request only after recovery is verified."
)


def _release_then_merge(decision: Mapping[str, Any]) -> bool:
    return _rec(decision).get("incident_order") == "release_then_merge"


def _with_order(effect: str) -> str:
    if _RELEASE_THEN_MERGE in effect:
        return effect
    return f"{effect} {_RELEASE_THEN_MERGE}"


def _delegate() -> dict[str, Any]:
    # "Escalate" in the old inbox, which posted an action the server never accepted. Handing a
    # decision to somebody else IS delegation, so it is called what it does and posts that.
    return _action(
        "delegate", "Hand to someone else", "neutral",
        "Moves this decision to the person or role you name; it stays open until they answer.",
        needs="delegate_to",
    )


_RETRY = ("Then retry the work: Retry on the failed step in Workflows, or on the build in "
          "Code Tasks. Approving this card would not retry anything.")

_REFUSAL_GUIDANCE: dict[str, dict[str, str]] = {
    "confluence": {
        "what_happened": (
            "A Confluence page you approved could not be published, so nothing was written "
            "(or Confluence already has a different version of the page)."),
        "what_to_do": (
            "Read the reason on the card. If the page moved, ask the agent for a new proposal; "
            "if the sign-in failed, reconnect Confluence in Setup."),
        "area": "setup",
        "link_label": "Open Setup",
    },
    "capacity": {
        "what_happened": (
            "BOSS tried to call a model and it had no capacity or credit left (a rate limit, "
            "used-up credit, or the model budget spent), so the work that asked stopped "
            "instead of retrying for ever."),
        "what_to_do": (
            "Add credit or raise the limit on the model account, or connect another model, in "
            "Setup. If the budget was the limit, raise it in Govern. " + _RETRY),
        "area": "setup",
        "link_label": "Fix in Setup",
    },
    "budget": {
        "what_happened": (
            "BOSS refused to spend because the work would have gone over the budget, so the "
            "step that asked failed."),
        "what_to_do": (
            "Raise the cap or wait for the budget window to reset in Govern. " + _RETRY),
        "area": "budget",
        "link_label": "Open Govern",
    },
    "tier2_frozen": {
        "what_happened": (
            "Spending has passed the point where the budget policy freezes high-risk (tier 2 "
            "and above) work, so BOSS refused to start it. Lower-risk work still runs."),
        "what_to_do": (
            "Raise the cap or the freeze threshold in Govern, or wait for the budget window "
            "to reset. " + _RETRY),
        "area": "budget",
        "link_label": "Open Govern",
    },
    "autoscale": {
        "what_happened": (
            "The budget is close to or over its cap, so BOSS did not add workers. Queued work "
            "still runs on the workers it already has, only more slowly."),
        "what_to_do": (
            "Nothing is needed if slower is fine. To let BOSS add workers, raise the cap in "
            "Govern. Approving this card would not add any."),
        "area": "budget",
        "link_label": "Open Govern",
    },
    "deferred": {
        "what_happened": (
            "The budget state defers this kind of work, so BOSS moved the job to run later. "
            "It is still queued and runs again by itself."),
        "what_to_do": (
            "Nothing is needed if it can wait. To run it sooner, raise the cap in Govern. "
            "Approving this card would not run it."),
        "area": "budget",
        "link_label": "Open Govern",
    },
    "rules_forbidden": {
        "what_happened": (
            "Egress or git refused this build with a rules 403 (the allow-list or the "
            "installation). That is an answer, not an outage, so BOSS did not retry it."),
        "what_to_do": (
            "Allow the repository, or point the build at one the rules will clone. "
            "Then Retry the build. Approving this card would not retry it."),
        "area": "setup",
        "link_label": "Open Setup",
    },
}


def guidance(decision: Mapping[str, Any]) -> Optional[dict[str, str]]:
    """What happened and what to do, for a decision that is a notice rather than a question."""
    family = _refusal_family(decision)
    if family is None:
        return None
    return dict(_REFUSAL_GUIDANCE[family])


def _general_approve(decision: Mapping[str, Any]) -> dict[str, Any]:
    if carries_out_on_approval(decision):
        return _action("approve", "Approve", "approve", "Carries out what this card proposes.")
    if _action_of(decision) in PARKED_CALL_ACTIONS:
        return _action(
            "approve", "Approve", "approve",
            "Records your answer; BOSS starts nothing from this card by itself. The build "
            "agent waiting on it reads the answer at once and carries on; a held tool call "
            "runs only if you approve. Your note is passed to the agent.")
    # The old text promised to carry the card out for EVERY general decision, and for most of
    # them nothing does: a "provide_github_token" card approved stayed exactly as it was.
    return _action(
        "approve", "Approve", "approve",
        "Records your approval. BOSS starts nothing from this card by itself; work that needs "
        "this approval can use it when it runs again.")


#: An always-on card's answers (ambient/asks.card_options) as the actions that carry them:
#: approve and reject are themselves; a third answer ("I'll take it" on a spent-budget card) is
#: sent as `revise`, which ambient/answers.on_answered carries like the others.
_AMBIENT_ACTION = {"approve": ("approve", "approve"), "reject": ("reject", "reject"),
                   # "Hold" (a squad's proposal, a mitigation) is carried as a refusal.
                   "hold": ("reject", "neutral")}


def _ambient_actions(decision: Mapping[str, Any]) -> list[dict[str, Any]]:
    """THE CARD'S OWN ANSWERS ARE ITS BUTTONS. An always-on card says what each answer does
    ("Give it $1 more", "Close it", "I'll take it"); drawn as Approve / Reject they promised
    nothing in particular. [] when the decision is not such a card or carries no answers."""
    if not is_ambient_card(decision):
        return []
    options = decision.get("options")
    if isinstance(options, str):
        try:
            options = json.loads(options)
        except ValueError:
            options = None
    if not isinstance(options, list) or not all(isinstance(o, Mapping) and o.get("label")
                                                for o in options):
        return []
    out: list[dict[str, Any]] = []
    for o in options:
        action, tone = _AMBIENT_ACTION.get(str(o.get("key")), ("revise", "neutral"))
        if any(a["action"] == action for a in out):
            continue                       # one button per action: the first answer names it
        out.append(_action(action, str(o["label"]), tone,
                           f"{o['label']}: BOSS carries this answer out at once."))
    return out + [_delegate()]


def _acceptance_options(decision: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """The acceptance step's `decision_options` when this card was parked by it, else None."""
    rec = _rec(decision)
    opts = rec.get("decision_options")
    if isinstance(opts, Mapping) and str(opts.get("kind") or "").startswith("acceptance_"):
        return dict(opts)
    if rec.get("capability") == "acceptance":
        return dict(opts) if isinstance(opts, Mapping) else {"kind": "acceptance_decide"}
    return None


def allowed_actions(decision: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every action a person may take on this decision right now, in display order.

    Empty means there is nothing to press: the decision is closed.
    """
    status = str(decision.get("status") or "")
    if status == "approved":
        # The approval happened; the only thing left is recording that it was carried out by
        # hand, which matters ONLY for the types BOSS cannot carry out itself. A deploy, a gate
        # or a merge BOSS ran itself showed "Mark executed" forever after it was done.
        if carries_out_on_approval(decision) or kind_of(decision) in (
                "workflow_gate", "deploy_gate", "architecture_review") \
                or _action_of(decision) in PARKED_CALL_ACTIONS:
            return []
        return [_action(
            "execute", "Mark executed", "approve",
            "Records what was carried out and where, for the audit trail.", needs="note")]
    if status not in _OPEN and not reopenable(decision):
        return []
    if _action_of(decision) in (
            "reconcile_legacy_model_exposure", "reconcile_legacy_provider_exposure"):
        # Approving recorded a go-ahead and started nothing, so the hold stayed open.
        # These two settles are what BudgetGovernor.resolve_legacy_exposure does.
        return [
            {**_action(
                "settle", "Settle at $0 (provider refused)", "approve",
                "Records that the provider refused the call, so nothing was spent, "
                "and closes this hold."),
             "settle_at": "zero"},
            {**_action(
                "settle", "Settle at the estimate", "neutral",
                "Records the original estimate as the cost, because the outcome could "
                "not be confirmed, and closes this hold."),
             "settle_at": "estimate"},
        ]
    kind = kind_of(decision)
    from .release_scope import needs_reason as _release_needs_reason

    if kind != "refusal" and _release_needs_reason(decision.get("recommendation")):
        # A RELEASE CARRYING REJECTED OR UNREVIEWED COMMITS (release_scope): shipping it is a
        # person's stated decision. The approval needs a reason and is sent forced, as a merge
        # with checks failing is; decisions.transition refuses anything else.
        ship = ("Ships every commit the card lists, including those from rejected or "
                "unreviewed runs. Say why: your reason is recorded with the release.")
        if _release_then_merge(decision):
            ship = _with_order(ship)
        return [
            _action("approve", "Ship with unreviewed commits", "reject", ship, needs="note"),
            _action("reject", "Don't ship", "reject",
                    "Nothing ships. Rebuild the fix from the serving commit to release it "
                    "on its own."),
            _delegate(),
        ]
    from .acceptance_notice import of_recommendation as _acceptance_of

    _acc = _acceptance_of(decision.get("recommendation"))
    if kind != "refusal" and _acc and _acc.get("needs_ack"):
        # AN APPROVAL AFTER ACCEPTANCE "NOT MET" (acceptance_notice): the person's stated
        # acknowledgement, sent forced like a release with unreviewed commits.
        return [
            _action("approve", "Approve with the gaps", "reject",
                    f"The run's Acceptance check is not met ({_acc.get('words')}). Approving "
                    "goes ahead anyway; say why — your words are recorded with the approval.",
                    needs="note"),
            _action("reject", "Reject", "reject",
                    "Nothing goes ahead. Fix the gaps the run report lists and run it again."),
            _delegate(),
        ]
    skipped = _rec(decision).get("spec_gate_skipped")
    if kind != "refusal" and isinstance(skipped, dict):
        # A SPEC ITS WORKFLOW DID NOT WAIT FOR (spec_gate.mark_gate_skipped): the build is
        # already running, so approving cannot mean "build it" — and must not start another.
        build = str(skipped.get("build_run_id") or "the run's build")
        return [
            _action("approve", "Acknowledge", "approve",
                    f"Records that you accept this spec. Starts nothing: {build} is already "
                    "building it."),
            _action("reject", "Reject", "reject",
                    f"Records that you do not accept this spec. {build} is not stopped by this "
                    "card; cancel it in Factory if it should not go on."),
        ]
    if kind == "refusal":
        return [_action(
            "reject", "Dismiss", "neutral",
            "Clears this notice from the queue. It does not retry anything; fix the cause and "
            "retry the work.")]
    if kind == "deploy_gate":
        return [
            _action("approve", "Ship it", "approve",
                    "Builds a container from this app and runs it on the bound host."),
            _action("reject", "Don't ship", "reject",
                    "Fails the Deploy step. Nothing is sent to any host."),
            _delegate(),
        ]
    acc_opts = _acceptance_options(decision)
    if acc_opts is not None and kind != "refusal":
        # A NOT-ACCEPTED BUILD (acceptance step, LLD §6.2): its buttons say what each answer
        # does. "Send back" is the card's own route (acceptance/console.send_back: a follow-up
        # from the ledger, then a re-check), so it is not an approve/reject here. Strict hides
        # "Accept": every open row must be waived on the Findings page first.
        if acc_opts.get("kind") == "acceptance_human_confirm":
            return [
                _action("approve", "Confirm", "approve",
                        "Records that a person checked the items only a person can judge; "
                        "the run carries on."),
                _action("reject", "Stop", "reject",
                        "Fails the acceptance step and the run stops there. The findings stay "
                        "open on the Findings page."),
                _delegate(),
            ]
        out = []
        if not acc_opts.get("requires_waiver"):
            out.append(_action(
                "approve", "Accept with tickets", "approve",
                "The run carries on with the gaps open: every one stays on the Findings page "
                "with its ticket. Say why; your reason is recorded.", needs="note"))
        out.append(_action(
            "reject", "Stop", "reject",
            "Fails the acceptance step and the run stops there. The findings stay open on the "
            "Findings page."))
        return out + [_delegate()]
    if kind == "workflow_gate" and _action_of(decision) == "review_proposed_rules":
        # THE RULES ARE ANSWERED ONE BY ONE in Graph › Rules review, never here: approving this
        # card approves no rule. It only ends the review (BOSS ends it by itself once the
        # scan's queue is empty).
        return [
            _action("approve", "Finish the review", "approve",
                    "Ends the review and the workflow continues. Approves no rule: rules still "
                    "proposed stay in Rules review."),
            _action("reject", "Stop the run", "reject",
                    "Fails the review step and the run stops there. Proposed rules stay in "
                    "Rules review."),
            _delegate(),
        ]
    if kind == "workflow_gate" and _action_of(decision) == "review_proposed_trace":
        # THE FINDINGS ARE ANSWERED ONE BY ONE in the regulatory trace review, never here:
        # approving this card approves no implemented_by or gap edge.
        return [
            _action("approve", "Finish the review", "approve",
                    "Ends the review and the workflow continues. Approves no finding: "
                    "proposed links stay in regulatory trace review."),
            _action("reject", "Stop the run", "reject",
                    "Fails the review step and the run stops there. Proposed links stay in "
                    "regulatory trace review."),
            _delegate(),
        ]
    if kind == "workflow_gate" and str(_rec(decision).get("reason_prompt") or "").strip():
        # A GATE WHOSE ANSWER IS A PERSON'S STATED DETERMINATION (the AML analyst decision, the
        # SAR filing): the reason is the record a later case is judged against, so the approval
        # is drawn open with its reason box and sent with it (forced + note, which
        # decisions.transition requires a note for). The step's own prompt says what to write.
        return [
            _action("approve", str(_rec(decision).get("reason_label") or "Decide"), "approve",
                    "Releases the step with your note as the determination and its reason; it "
                    "is recorded for later cases.", needs="note"),
            _action("reject", "Stop the run", "reject",
                    "Fails the step. Nothing is decided and the case stays open."),
            _delegate(),
        ]
    if (kind == "workflow_gate" and _release_then_merge(decision)
            and str(_rec(decision).get("capability") or "") == "release_approval"):
        # AN INCIDENT'S RELEASE, beside the fix's pull request. This card is what ships.
        # The pull request is merged only after recovery; its own card says so.
        return [
            _action("approve", "Approve the release", "approve",
                    _with_order("Releases the step and the workflow continues from it.")),
            _action("reject", "Don't ship", "reject",
                    "Nothing ships. The pull request stays unmerged."),
            _delegate(),
        ]
    if kind == "workflow_gate" and isinstance(_rec(decision).get("stack_card"), dict):
        # THE BRIEF'S STACK WAS SWAPPED. Three answers, and no "Request changes": the runner
        # reads approved and rejected only. Accept alt approves the PRD's stack. Enable
        # toolchain and Stop reject the step, so the run does not build the substitute.
        card = _rec(decision)["stack_card"]
        effects = {
            "enable_toolchain": (
                "Stops the run. The brief's stack stays the one to build once its toolchain "
                "is turned on. Nothing is swapped."),
            "accept_alt": "Approves the PRD's stack. The build continues with that stack.",
            "stop": "Stops the run. The brief's stack is not swapped.",
        }
        buttons = []
        for opt in card.get("options") or []:
            if not isinstance(opt, dict):
                continue
            name = str(opt.get("action") or opt.get("key") or "")
            label = str(opt.get("label") or "")
            if not name or not label:
                continue
            tone = "approve" if name == "accept_alt" else (
                "reject" if name == "stop" else "neutral")
            buttons.append(_action(name, label, tone,
                                   effects.get(name, "Records this answer on the stack question.")))
        if buttons:
            return buttons
    if kind == "workflow_gate":
        # No "Request changes": the workflow runner reads approved, rejected and expired, and
        # a gate parked in revision_requested left its run waiting for ever.
        return [
            _action("approve", "Approve", "approve",
                    "Releases the step and the workflow continues from it."),
            _action("reject", "Reject", "reject",
                    "Fails the step. The run stops there unless you retry it."),
            _delegate(),
        ]
    if kind == "architecture_review":
        # Only a PERSON may approve (architecture_docs.require_a_person). Request changes does
        # something here: the architect writes the next version from the note.
        return [
            _action("approve", "Approve", "approve",
                    "Approves this version. The step completes and every later build step "
                    "receives this architecture in its brief."),
            _action("revise", "Request changes", "neutral",
                    "Sends it back to the architect with your note; a new version comes back "
                    "here for approval.", needs="note"),
            _action("reject", "Reject", "reject",
                    "Rejects the architecture. The step fails and the run stops there."),
            _delegate(),
        ]
    if _action_of(decision) == "execution_stage":
        # A WORK ITEM'S REVIEW OR APPROVAL STAGE (execution_policy, BOSSAPP-831). Sending it back
        # always says why: the comment is what the worker reads.
        rec = _rec(decision)
        return [
            _action("approve", "Approve", "approve",
                    "Passes this stage: the next stage is asked, or the work item completes "
                    "and what it was blocking starts.",
                    needs="note" if rec.get("comment_required") else None),
            _action("revise", "Send back", "neutral",
                    "Returns the work to whoever did it, with your comment. After "
                    f"{rec.get('max_rounds') or 3} rounds it escalates to the responsible person.",
                    needs="note"),
            _delegate(),
        ]
    if _action_of(decision) == "start_recheck_followup":
        # A RE-CHECK'S FINDINGS (change_recheck): nothing is built until a person says so.
        usd = (_rec(decision).get("estimate") or {}).get("usd")
        n = len(_rec(decision).get("findings") or [])
        # WHAT PRESSING IT DOES, in numbers (BOSSAPP-1354): the card's follow-on line is this.
        build = (f"a follow-up build of {n} item{'s' if n != 1 else ''}" if n
                 else "a follow-up build")
        return [
            _action("approve", f"Fix these (about ${float(usd):.2f})" if usd is not None
                    else "Fix these", "approve",
                    f"Starts {build} on this change's branch"
                    + (f", about ${float(usd):.2f}" if usd is not None else "")
                    + ", that fixes the re-check's findings. Needs the Steer builds permission."),
            _action("reject", "Not now", "reject",
                    "Nothing is built. The findings stay open in the ledger."),
            _delegate(),
        ]
    if _action_of(decision) == "retry_when_secret_set":
        # A BUILD WAITING ON A SECRET ONLY A PERSON CAN SET (checks_failing.wait_for_person).
        return [
            _action("approve", "Retry once set", "approve",
                    "Runs the build's checks again on the same branch and pull request, now "
                    "that the secret is set."),
            _action("reject", "Stop waiting", "reject",
                    "The build stops waiting; its draft pull request stays open."),
            _delegate(),
        ]
    if _action_of(decision) == "failure_owner.retry":
        # A FAILURE BOSS COULD NOT FIX ITSELF (failure_owner): the card says what to do and why
        # BOSS could not; the person does it, then says so here.
        return [
            _action("approve", "Done — retry", "approve",
                    "Runs it again now, as you. BOSS keeps owning it: if it fails again, BOSS "
                    "tries its fixes once more before it asks you."),
            _action("reject", "Leave it", "reject",
                    "BOSS stops trying. The failure stays on its page, marked as your call."),
            _delegate(),
        ]
    if _action_of(decision) == "answer_form":
        # A TYPED QUESTION (typed_forms, BOSSAPP-832): the answer is the form.
        return [
            _action("approve", "Send answer", "approve",
                    "Records your answer and the agent that asked carries on with it; accepted "
                    "suggestions become work items.", needs="form"),
            _action("reject", "Decline", "reject",
                    "Tells the agent you will not answer, and why.", needs="note"),
            _delegate(),
        ]
    from .decision_options import describe_effect, options_of

    if _action_of(decision) == "choose_option" and options_of(decision):
        # OPTIONS WITH SIGNED EFFECTS (decision_options, BOSSAPP-879): one button per option,
        # each carrying its option id (as a settle carries settle_at); its effect says what runs.
        # (A card whose options cannot be read falls through to the general buttons, and its
        # approve is refused by the transition: "pick one of the options".)
        offered = []
        for option in options_of(decision):
            words = "; ".join(describe_effect(e) for e in option.get("effects") or [])
            offered.append({**_action(
                "approve", str(option.get("label") or option.get("id")), "approve",
                (f"Carries out: {words}. A target changed since the question was asked is "
                 "skipped." if words else "Records this choice; it carries nothing out.")),
                "choose": option.get("id")})
        if _rec(decision).get("held_run_id"):
            # A RUN HELD FOR A BOSS CODE CHANGE (run_code_pins, BOSSAPP-1518): declining the
            # card leaves the run held, answerable on its own page.
            return [*offered,
                    _action("reject", "Leave it held", "neutral",
                            "Closes this card. The run stays held, and nothing runs, until "
                            "someone resumes, migrates or cancels it on the run's page."),
                    _delegate()]
        return [
            *offered,
            _action("reject", "None of these", "reject",
                    "Declines every option; nothing is carried out."),
            _delegate(),
        ]
    if _action_of(decision) == "ticket_pickup":
        # A TICKET LABELLED FOR BOSS (ticket_sync.pickup, BOSSAPP-1047): nothing is imported
        # until Start it.
        key = str(_rec(decision).get("key") or "the ticket")
        return [
            _action("approve", "Start it", "approve",
                    f"Imports {key} as a work item and starts its build; BOSS posts progress on "
                    "the ticket."),
            _action("reject", "Not now", "reject",
                    f"Nothing is imported. {key} stays where it is; import it later from Tickets."),
            _delegate(),
        ]
    if _action_of(decision) == "ticket_changed_mid_run":
        # A TICKET THAT CHANGED WHILE BOSS WAS BUILDING IT (ticket_sync.check_ticket_changed).
        return [
            _action("approve", "Include it", "approve",
                    "The run takes the ticket's new acceptance criteria from its next step on."),
            _action("reject", "Next ticket", "reject",
                    "This build finishes as it was asked; the change is left for the next "
                    "ticket."),
            _delegate(),
        ]
    if _action_of(decision) == "approve_designed_workflow":
        # A WORKFLOW BOSS DESIGNED (workflow_design_review, BOSSAPP-1572): only a person approves
        # it, and a rejection says why — the reason is kept and the standard keeps running.
        fallback = str(_rec(decision).get("fallback") or "its standard workflow")
        return [
            _action("approve", "Approve to library", "approve",
                    "Publishes this workflow to the project's library as a new version, with "
                    "where it came from. It can be edited and forked like any other; no run is "
                    "started from this card."),
            _action("reject", "Reject", "reject",
                    f"Keeps it out of the library and records your reason. The project keeps "
                    f"running {fallback}.", needs="note"),
            _delegate(),
        ]
    if _action_of(decision) == "role.hire":
        # AN AGENT'S PROPOSED HIRE (agent_requests, BOSSAPP-884): nothing exists until Hire.
        name = str((_rec(decision).get("draft") or {}).get("name") or "the agent")
        return [
            _action("approve", "Hire", "approve",
                    f"Creates {name} exactly as drafted (purpose, skills, reporting line), with "
                    "you as its sponsor."),
            _action("reject", "Don't hire", "reject", "Nothing is created; the agent is told."),
            _delegate(),
        ]
    if _action_of(decision) == "budget.override":
        # AN AGENT'S BUDGET OVERRIDE FOR ONE BUILD (agent_requests, BOSSAPP-884).
        extra = int((_rec(decision).get("override") or {}).get("extra_usd_micros") or 0)
        return [
            _action("approve", f"Allow ${extra / 1_000_000:.2f} over", "approve",
                    "This build (and its retries) may spend up to the cap plus this amount for "
                    "7 days; no other build gains room. A build the cap stopped is resumed."),
            _action("reject", "Keep the cap", "reject",
                    "The cap stands; the build stays stopped until the cap has room."),
            _delegate(),
        ]
    if _action_of(decision) in ("deploy_host", "deploy_stack"):
        # A DEPLOY SAYS WHAT IT DOES: the approval ships to a host, under its ChangeSet.
        return [
            _action("approve", "Approve deploy", "approve",
                    "BOSS deploys it to the host, checks its health, and rolls back if the "
                    "check fails."),
            _action("reject", "Reject", "reject",
                    "Nothing is deployed and the host is not contacted."),
            _delegate(),
        ]
    if kind == "change_set":
        # ONE DECISION FOR EVERY PR OF A MULTI-REPO CHANGE: no per-PR approval exists, so there
        # is no Delegate either — the set is approved as one by someone who may approve it.
        n = len(_rec(decision).get("pull_requests") or [])
        from .checks_failing import of_decision

        if of_decision(decision) is not None:
            # CHECKS FAILING ON A PR OF THE SET (change_sets.set_checks_failing): the merge is a
            # person's stated decision, sent as a forced merge with their reason
            # (ci_gate.refuse_approval refuses anything else); keeping it blocked is the other.
            return [
                _action("approve", f"Merge all {n} with checks failing" if n else
                        "Merge with checks failing", "reject",
                        "Merges every pull request of the set although BOSS's checks are failing on "
                        "some of them. Say why: your reason is recorded with the merge.", needs="note"),
                _action("revise", "Send back", "neutral",
                        "Every pull request gets a fix build from your note; the set is reviewed and "
                        "asked again.", needs="note"),
                _action("reject", "Keep blocked", "reject",
                        "Nothing is merged or deployed. The pull requests stay open."),
            ]
        return [
            _action("approve", f"Approve and ship all {n}" if n else "Approve and ship", "approve",
                    "Merges every pull request of the set at the reviewed commits, in dependency order, "
                    "then deploys them together. A failed merge reverts the ones that landed."),
            _action("revise", "Send back", "neutral",
                    "Every pull request gets a fix build from your note; the set is reviewed and asked "
                    "again.", needs="note"),
            _action("reject", "Reject", "reject",
                    "Nothing is merged or deployed. The pull requests stay open."),
        ]
    if kind == "pull_request":
        from .checks_failing import of_decision

        if of_decision(decision) is not None:
            # CHECKS FAILING (checks_failing.py): the merge is a person's stated decision. The
            # approval needs a reason and is sent as a forced merge (ci_gate.refuse_approval
            # refuses anything else); keeping it blocked is the other answer.
            failing = ("Merges this pull request although BOSS's checks are failing. Say why: "
                       "your reason is recorded with the merge.")
            if _release_then_merge(decision):
                failing = _with_order(failing)
            return [
                _action("approve", "Merge with checks failing", "reject", failing, needs="note"),
                _action("reject", "Keep blocked", "reject",
                        "The pull request stays open and unmerged while its follow-up build "
                        "fixes the failing checks."),
                _delegate(),
            ]
        # No "Request changes" either. Nothing reads a PR review's revision_requested, and the
        # status could no longer be approved, so a PR sent back that way could never be merged
        # from BOSS. Changing the code is a new build, which Factory starts from a note.
        if _release_then_merge(decision):
            # THE FIX'S PULL REQUEST, beside the release card. Merging is not what ships.
            return [
                _action("approve", "Merge after recovery", "approve", _RELEASE_THEN_MERGE),
                _action("reject", "Keep blocked", "reject",
                        "The pull request stays open and unmerged. To have BOSS change it, open "
                        "the app in Factory and use Add a feature or Rebuild with a fresh spec, "
                        "saying what to change."),
                _delegate(),
            ]
        from .local_repo_host import is_local_pr_url

        # A local change set is "the change", never a pull request (BOSSAPP-946).
        what = "The change" if is_local_pr_url(_rec(decision).get("pull_request_url")) \
            else "The pull request"
        if is_local_review(decision):
            # A LOCAL change is reviewed in BOSS (BOSSAPP-948): Request changes starts the fix
            # round on its branch, with the person's line comments as required inputs.
            return [
                _action("approve", "Approve and merge", "approve",
                        "Authorizes the merge; BOSS merges once its own checks pass and every "
                        "comment from people is resolved."),
                _action("revise", "Request changes", "neutral",
                        "Starts a fix round on the change's branch from your note and your line "
                        "comments; the agent answers each one.", needs="note"),
                _action("reject", "Keep blocked", "reject",
                        f"{what} stays open and unmerged."),
                _delegate(),
            ]
        return [
            _action("approve", "Approve and merge", "approve",
                    "Authorizes the merge; BOSS merges once its own checks pass."),
            _action("reject", "Keep blocked", "reject",
                    f"{what} stays open and unmerged. To have BOSS change it, open "
                    "the app in Factory and use Add a feature or Rebuild with a fresh spec, "
                    "saying what to change."),
            _delegate(),
        ]
    ambient = _ambient_actions(decision)
    if ambient:
        return ambient
    actions = [
        _general_approve(decision),
        _action("reject", "Reject", "reject", "Declines it; nothing is carried out."),
    ]
    if consumes_revision(decision):
        actions.append(_action(
            "revise", "Request changes", "neutral",
            ("The PRD's author rewrites it from your note (or asks you one question) and "
             "shows you the new version; nothing is published until you approve."
             if is_prd_publish(decision) else
             "BOSS plans again from your note, checks the new plan against the brief, and asks "
             "you again; no code is written until then."
             if _action_of(decision) == "resume_code_task" else
             "Sends the proposal back with your note; nothing is applied until it returns."),
            needs="note"))
    actions.append(_delegate())
    return actions


def on_the_boundary(decision: Mapping[str, Any]) -> bool:
    """Is this decision one of the kinds only a person decides (decide_list: production deploy,
    merge to the default branch, spend above the cap, secrets, outside messages, deleting data,
    who can do what)?"""
    from .decide_list import classify

    try:
        return classify(decision) is not None
    except Exception:  # noqa: BLE001 — an unreadable row is not on the boundary
        return False


def never_expires(decision: Mapping[str, Any]) -> bool:
    """A QUESTION ON THE COMPLIANCE BOUNDARY NEVER SILENTLY EXPIRES.

    Its default is hold, so a passing deadline applies nothing: expiring it could only hide it.
    Four "Approve code change" merges for the helpdesk security fixes (dec_409e473b…,
    2026-11-08) went to `expired` 24 h after they were asked and dropped out of Needs you, the
    bell and Approvals' default view while their runs sat "waiting on PR #3 to be merged".
    So such a decision stays open past its deadline and ages from when it was asked:
    DecisionService.expire_overdue clears the deadline and records ONE `decision.overdue`
    reminder instead of expiring it, and reopens one that expired before this rule while a
    waiting workflow step still waits on it."""
    if str(decision.get("default_action") or "hold").lower() != "hold":
        return False
    return on_the_boundary(decision)


def reopenable(decision: Mapping[str, Any]) -> bool:
    """A decision in a status that looks closed but can still be answered.

    An expired hold-default decision applied nothing (see DecisionService.transition). A
    decision parked in `revision_requested` whose type does not read that status is the same
    dead end: before this contract, "Request changes" was offered on pull requests and every
    general card, and those decisions sit in that status on real installs with no way to
    approve them. Answering reopens them.
    """
    status = str(decision.get("status") or "")
    if status in _REOPENABLE:
        return str(decision.get("default_action") or "hold").lower() == "hold"
    if status == "revision_requested":
        return not consumes_revision(decision)
    return False


#: Where a decision belongs in front of the operator. ONE answer, read by every surface that
#: counts or filters decisions: the Approvals inbox, the Command Center and the v2 queue.
#:
#: WHY ONE. Review round 2 found three definitions of "needs the operator". The Command Center
#: counted pending and delegated; the inbox counted any card the engine offered an answer on,
#: which swept in every expired hold-default decision (127 of 165 on the live project, some of
#: them "Approve and merge" on pull requests from weeks ago); the v2 queue counted every
#: revision_requested, including the ones waiting on the proposer. The landing page and the
#: inbox disagreed about what was waiting.
#:
#:   needs_action  pending or delegated and not past its deadline, or parked in a
#:                 revision_requested nothing reads (the stuck pull requests): the operator is
#:                 the only way it moves.
#:                 A question on the compliance boundary (never_expires) is needs_action
#:                 past its deadline: it never expires.
#:   expired       expired with a hold default, so nothing was applied and it can still be
#:                 answered. Shown in its own group with its age, never in the default view:
#:                 most of these are about work that has long moved on.
#:   resolved      everything else, including a revision_requested that the proposer is
#:                 working on.
ATTENTION = ("needs_action", "expired", "resolved")

#: The statuses a needs_action or expired decision can be in. A reader that selects in SQL
#: selects these and classifies the rows with `attention`; the rule itself is never in SQL.
#: An open question no step of a running workflow waits on stops counting towards the bell
#: after this many days (DecisionService.retire_unwaited): it moves to Expired, still answerable.
UNWAITED_AFTER_DAYS = 14
UNWAITED_NOTE = ("No work waits on this any more, so it no longer counts as needing you. "
                 "Nothing was applied; it can still be answered under Expired.")
ATTENTION_CANDIDATE_STATUSES = ("pending", "delegated", "revision_requested", "expired")
#: The statuses a needs_action decision can be in (the same, without expired).
NEEDS_ACTION_CANDIDATE_STATUSES = ("pending", "delegated", "revision_requested")


def _deadline_passed(decision: Mapping[str, Any], now: Optional[datetime]) -> bool:
    deadline = decision.get("deadline_at")
    if isinstance(deadline, str):
        try:
            deadline = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
        except ValueError:
            return False
    if not isinstance(deadline, datetime):
        return False
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return deadline <= (now or datetime.now(timezone.utc))


def attention(decision: Mapping[str, Any], now: Optional[datetime] = None) -> str:
    """Which of ATTENTION this decision is in, right now.

    A pending decision past its deadline is classified as the expiry would leave it. The inbox
    runs `expire_overdue` before it reads and the Command Center does not (it is a read), so
    without this a card overdue by a minute counted as waiting on the landing page and as
    expired in the inbox.
    """
    status = str(decision.get("status") or "")
    held = never_expires(decision)
    if status in _OPEN and _deadline_passed(decision, now) and not held:
        status = "expired"
    if status in _OPEN:
        return "needs_action"
    if status == "revision_requested":
        return "resolved" if consumes_revision(decision) else "needs_action"
    if status in _REOPENABLE and reopenable({**dict(decision), "status": status}):
        # A boundary question an older build expired is back in needs_action only once the
        # sweep reopens it, and it does so only while work still waits on it
        # (DecisionService.reopen_boundary_decisions); the rest stay in this group.
        return "expired"
    return "resolved"


def _sort_key(row: Mapping[str, Any]) -> tuple:
    deadline = row.get("deadline_at")
    created = row.get("created_at")
    return (
        -int(row.get("risk_tier") or 0),
        deadline is None, str(deadline or ""),
        str(created or ""),
    )


def waiting_on_operator(connection, project_id: str, *, now: Optional[datetime] = None,
                        include_expired: bool = False, min_risk_tier: Optional[int] = None,
                        task_ids: Optional[list[str]] = None) -> list[dict[str, Any]]:
    """Every decision in the project that `attention` puts in front of the operator.

    THE ONE READER for "how many decisions are waiting on you". Review round 3 found the
    Approvals nav badge saying 2 while the inbox and the Command Center said 3 over the same
    rows: GET /v1/status counted `status IN ('pending', 'delegated')` itself and so left out a
    pull request parked in a dead-end revision_requested. The Workflow screen's Decisions KPI,
    the dashboard's Awaiting You, the chat's factory briefing, health, ops and Metatron each
    kept the same list of their own. They all read this now, and
    engine/tests/test_every_surface_agrees_on_what_needs_the_operator.py fails on any reader
    in engine/ or apps/ that writes its own list again.

    Candidates are selected in SQL and classified here, never in SQL, so the rule lives in one
    place. Sorted most urgent first: highest risk, nearest deadline, oldest. `include_expired`
    adds the expired hold-default decisions that can still be answered.
    """
    from sqlalchemy import bindparam, text

    statuses = ATTENTION_CANDIDATE_STATUSES if include_expired else NEEDS_ACTION_CANDIDATE_STATUSES
    where = ["project_id = :project_id", "status IN :statuses"]
    params: dict[str, Any] = {"project_id": project_id, "statuses": list(statuses)}
    binds = [bindparam("statuses", expanding=True)]
    if min_risk_tier is not None:
        where.append("risk_tier >= :min_risk_tier")
        params["min_risk_tier"] = int(min_risk_tier)
    if task_ids is not None:
        if not task_ids:
            return []
        where.append("task_id IN :task_ids")
        params["task_ids"] = list(task_ids)
        binds.append(bindparam("task_ids", expanding=True))
    statement = text(
        "SELECT * FROM decisions WHERE " + " AND ".join(where)
    ).bindparams(*binds)
    wanted = {"needs_action", "expired"} if include_expired else {"needs_action"}
    rows = [dict(r) for r in connection.execute(statement, params).mappings().all()]
    # A STUCK CARD WHOSE CAUSE BOSS CAN RE-CHECK LIVE ("no worker is taking work") is shown only
    # while that cause still holds now (cleared_causes.stale_now); the sweep withdraws the rest.
    from .cleared_causes import stale_now

    stale = stale_now(connection, rows)
    return sorted(one_question_per_pull_request(r for r in rows if attention(r, now) in wanted
                                                and str(r.get("id")) not in stale),
                  key=_sort_key)


def waiting_on_operator_by_project(connection, project_ids, *, now: Optional[datetime] = None
                                   ) -> dict[str, list[dict[str, Any]]]:
    """`waiting_on_operator` for many projects in ONE read (the Projects list, the rail): the same
    candidates, the same live re-check and the same classification, grouped by project. The
    summary used to call the single-project reader once per project — 28 projects, 28 reads and
    28 live re-checks on every console load (console navigation perf, 2026-12-08)."""
    from sqlalchemy import bindparam, text

    ids = list(dict.fromkeys(str(p) for p in project_ids if p))
    out: dict[str, list[dict[str, Any]]] = {pid: [] for pid in ids}
    if not ids:
        return out
    statement = text(
        "SELECT * FROM decisions WHERE project_id IN :project_ids AND status IN :statuses"
    ).bindparams(bindparam("project_ids", expanding=True), bindparam("statuses", expanding=True))
    rows = [dict(r) for r in connection.execute(
        statement, {"project_ids": ids, "statuses": list(NEEDS_ACTION_CANDIDATE_STATUSES)}
    ).mappings().all()]
    from .cleared_causes import stale_now

    stale = stale_now(connection, rows)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        grouped.setdefault(str(r.get("project_id")), []).append(r)
    for pid, project_rows in grouped.items():
        if pid in out:
            out[pid] = sorted(one_question_per_pull_request(
                r for r in project_rows
                if attention(r, now) == "needs_action" and str(r.get("id")) not in stale),
                key=_sort_key)
    return out


def one_question_per_pull_request(rows) -> list[dict[str, Any]]:
    """ONE MERGE QUESTION PER PULL REQUEST, on every surface: of two open "approve this code
    change" questions about the same pull request, only the newest is waiting on a person.
    run_decisions.withdraw_superseded_pr_questions closes the older one when a build settles;
    until then (minutes, for two runs that both claimed PR #2 — helpdesk-ai-v3, 2026-11-07)
    every badge, the bell and Needs you showed "Merge PR #2" twice."""
    rows = list(rows)
    newest: dict[str, Any] = {}
    for r in rows:
        rec = _rec(r)
        url = str(rec.get("pull_request_url") or "")
        if rec.get("action") != "review_pull_request" or not url:
            continue
        if url not in newest or str(r.get("created_at") or "") > str(
                newest[url].get("created_at") or ""):
            newest[url] = r
    keep = {id(r) for r in newest.values()}
    return [r for r in rows
            if not (_rec(r).get("action") == "review_pull_request"
                    and str(_rec(r).get("pull_request_url") or "")
                    and id(r) not in keep)]


def count_waiting_on_operator(connection, project_id: str, *, now: Optional[datetime] = None,
                              min_risk_tier: Optional[int] = None) -> int:
    """How many decisions need the operator: the number every badge and KPI shows."""
    return len(waiting_on_operator(connection, project_id, now=now,
                                   min_risk_tier=min_risk_tier))


def describe(decision: Mapping[str, Any], now: Optional[datetime] = None) -> dict[str, Any]:
    """The fields every decision card carries: kind, actions, guidance and attention."""
    return {
        "kind": kind_of(decision),
        "allowed_actions": allowed_actions(decision),
        "guidance": guidance(decision),
        "attention": attention(decision, now),
    }


class DecisionActionNotAllowed(ValueError):
    """The action is not one this decision offers. The message says what to do instead."""


def require_allowed(decision: Mapping[str, Any], action: str) -> None:
    """Refuse an action the decision does not offer, saying what would help.

    Only the KIND is enforced here. Whether the status allows it (already approved, expired
    with a non-hold default) stays with the transition itself, which has always answered that
    and words it for the case.
    """
    kind = kind_of(decision)
    offered = {a["action"] for a in allowed_actions({**dict(decision), "status": "pending"})}
    offered.add("execute")
    if action in offered:
        return
    if kind == "refusal":
        hint = guidance(decision) or {}
        raise DecisionActionNotAllowed(
            f"This is a notice, not a question: {hint.get('what_happened', '')} "
            f"{action.capitalize()} would not change anything. {hint.get('what_to_do', '')} "
            "Dismiss it once you have."
        )
    if action == "revise":
        raise DecisionActionNotAllowed(
            "Nothing reads a request for changes on this decision, and it could not be "
            "approved afterwards. Reject it to decline, or approve it. To change the work "
            "itself, start that change: for an app, Add a feature or Rebuild with a fresh "
            "spec in Factory."
        )
    raise DecisionActionNotAllowed(
        f"'{action}' is not available on a {kind.replace('_', ' ')} decision. "
        f"Choose one of: {', '.join(sorted(offered - {'execute'}))}."
    )
