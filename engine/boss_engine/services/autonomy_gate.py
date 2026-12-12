"""THE ONE CHOKE POINT for dev autonomy (BOSSAPP-1441): which cards BOSS answers itself.

The operator, 2026-11-23, the third time: "I dont like everytime asking me to do stuff.. it is
unnecessary ask, that too for development, it makes sense for PROD deployment and other fixes
that release to PROD. But for local development I dont need to validate just make the output..
then human can validate it." And earlier: "BOSS agents are supposed to fix autonomously without
help unattended."

Every card BOSS raises already goes through `core._create_blocking_decision_postgres` (and the
direct inserts the producer scan names). That sink calls `on_created` here. `route` classifies the
card by its action (`ACTIONS`, or `GATES` for a workflow gate), resolves production through
services/production.py from the card's own ids, and reads the policy (services/autonomy_policy.py).

When the answer is ACT the card is still written — one audit trail — and is then decided with the
SAME follow-on a person's Approve runs (DecisionService.transition, so a merge merges, a deploy
deploys, a plan resumes its build). It is recorded as decided by `autonomy:dev:<agent>`
("Decided by <Agent> under dev autonomy"), with the verdict, the evidence and an undo kind on the
card (`recommendation.autonomy`) and a `decision.auto_decided` event. It is decided AFTER the
producer's transaction commits (the producer still links its run to the card after creating it),
by a short-lived thread, and by the scheduler's sweep as the backstop.

Outside production a card may wait for a person ONLY for these classes (ALLOWED_DEV_WAITS,
pinned by test_only_allowed_classes_wait_outside_production):
  * ask_credential   a real credential a person types (a secret, a sign-in, a missing key)
  * ask_spend        spend beyond the budget the person set (plus the dev top-up)
  * explicit_stop    a stop a PERSON set ("Review the plan first", a tool set to ask, a review
                     stage with people on it, "Review always-on builds before they start")
  * ask_prod_release a release to the public or to production by construction
  * ask_product_choice a spec the panel could not finish without the requester: its PRD ends
                     `BUILD READINESS: ASK <question>` (a parsed blocking product choice, asked
                     BEFORE the build starts; never mid-build, never on a model's formatting)
And every ask_prod_only card asks when the resolver says production — an unlabelled remote, an
unknown target, a merge into a default branch whose destination nobody set.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping, Optional

from sqlalchemy import text

from ..db import release_failed_savepoint

log = logging.getLogger(__name__)

# ---- classes ----------------------------------------------------------------------------------

ACT = "act"                         # carry it out and log it
ACT_CAPPED = "act_capped"           # carry it out within the dev top-up / tier cap
NOTICE = "notice"                   # a notice, not a question: acknowledge and log
ASK_PROD_ONLY = "ask_prod_only"     # act outside production, ask in production (or unknown)
ASK_CREDENTIAL = "ask_credential"
ASK_SPEND = "ask_spend"
EXPLICIT_STOP = "explicit_stop"
ASK_PROD_RELEASE = "ask_prod_release"
ASK_PRODUCT_CHOICE = "ask_product_choice"

CLASSES = (ACT, ACT_CAPPED, NOTICE, ASK_PROD_ONLY, ASK_CREDENTIAL, ASK_SPEND, EXPLICIT_STOP,
           ASK_PROD_RELEASE, ASK_PRODUCT_CHOICE)
#: The only reasons a card may wait for a person OUTSIDE production.
ALLOWED_DEV_WAITS = frozenset({ASK_CREDENTIAL, ASK_SPEND, EXPLICIT_STOP, ASK_PROD_RELEASE,
                               ASK_PRODUCT_CHOICE})
#: The classes BOSS answers itself in development.
ACTS_IN_DEV = frozenset({ACT, ACT_CAPPED, NOTICE, ASK_PROD_ONLY})

ACTOR_PREFIX = "autonomy:dev:"
EVENT = "decision.auto_decided"

# ---- undo -------------------------------------------------------------------------------------

#: Undo kinds with a handler (`undo`). A kind starting `none:` has no undo, and says why.
UNDO_KINDS = ("send_back", "revert_merge", "rollback_deploy", "revoke_grant", "disable_skill",
              "remove_self_fix", "cancel_run", "restore_capacity")
NONE_RECORD = "none:it only recorded an answer; nothing was carried out that can be taken back"
NONE_NOTICE = "none:a notice; acknowledging it changed nothing"
NONE_SPEND = "none:spend cannot be recalled; lower the top-up in the autonomy policy"
NONE_RETRY = "none:a retry only re-ran the work; there is nothing to take back"
NONE_VERSION = "none:the previous version stays in its history; restore it from there"
NONE_PUBLISH = "none:a draft or page can be edited or deleted where it was written"
NONE_DELETE = "none:deleted storage cannot be restored by undoing this decision"


@dataclass(frozen=True)
class Rule:
    cls: str
    undo: str
    agent: str
    #: Where its production verdict comes from: target | merge | install | incident | ""
    scope: str = ""


def _r(cls: str, undo: str, agent: str, scope: str = "") -> Rule:
    return Rule(cls, undo, agent, scope)


_EM = "engineering_captain"
_RM = "release_manager"
_DM = "deployment_manager"
_PM = "product_manager"
_FIN = "finops_sentinel"
_INF = "infra_steward"
_SEC = "security_reviewer"
_SRE = "infra_steward"

#: EVERY ACTION BOSS WRITES ON A CARD (decision_actions.KNOWN_ACTIONS and the producer scan).
ACTIONS: dict[str, Rule] = {
    # A. build pipeline
    "resume_code_task": _r(ACT, "send_back", _EM),
    "review_plan_draft": _r(ACT, "send_back", _EM),
    "review_pull_request": _r(ASK_PROD_ONLY, "revert_merge", _RM, "merge"),
    "approve_change_set": _r(ASK_PROD_ONLY, "revert_merge", _RM, "merge"),
    "retry_when_secret_set": _r(ASK_CREDENTIAL, NONE_RECORD, _EM),
    "start_recheck_followup": _r(ACT_CAPPED, "cancel_run", _EM),
    "start_delivery_workflow": _r(ACT, "cancel_run", _EM),
    "waive_finding": _r(ACT, NONE_RECORD, _SEC),
    "restore_model_capacity_or_raise_budget": _r(ASK_SPEND, NONE_SPEND, _FIN),
    "model_capacity_exhausted": _r(ASK_SPEND, NONE_SPEND, _FIN),
    "model_capacity_denied": _r(ASK_SPEND, NONE_SPEND, _FIN),
    "allow_repository_or_change_clone_target": _r(ASK_PROD_RELEASE, NONE_NOTICE, _INF),
    "rules_forbidden": _r(ASK_PROD_RELEASE, NONE_NOTICE, _INF),
    "configure_target_github_and_retry_phase": _r(ASK_CREDENTIAL, NONE_RECORD, _EM),
    "fix_phase_spec_and_retry": _r(ACT, NONE_RECORD, _EM),
    "stuck_work_needs_person": _r(ASK_CREDENTIAL, NONE_NOTICE, _EM),
    "failure_owner.retry": _r(ACT, NONE_RETRY, _EM),
    "grant_builder_authority": _r(ASK_PROD_RELEASE, NONE_RECORD, _EM),
    "review_always_on_build": _r(EXPLICIT_STOP, NONE_RECORD, _EM),
    "sign_in_to_subscription_again": _r(ASK_CREDENTIAL, NONE_RECORD, _INF),
    # B. spec, PRD, architecture, meetings
    "execute_agent_tool": _r(ACT, "send_back", _PM),
    "review_architecture": _r(ACT, "send_back", "chief_architect"),
    "review_stalled_meeting": _r(ACT, NONE_RECORD, _PM),
    "decide": _r(ACT, NONE_RECORD, _PM),
    "choose_option": _r(ACT, NONE_RECORD, _PM),
    "answer_form": _r(ACT, NONE_RECORD, _PM),
    "execution_stage": _r(ACT, NONE_RECORD, _PM),
    "ticket_pickup": _r(ACT, "cancel_run", _PM),
    "ticket_changed_mid_run": _r(ACT, NONE_RECORD, _PM),
    "resume_workflow": _r(ACT, NONE_RECORD, _PM),
    "review_proposed_rules": _r(ACT, NONE_RECORD, _PM),
    "review_proposed_trace": _r(ACT, NONE_RECORD, _PM),
    # C. agent tool calls, grants, skills, prompts
    "resume_agent_run": _r(ACT_CAPPED, NONE_RECORD, "software_engineer"),
    "resume_interrupt": _r(ACT_CAPPED, NONE_RECORD, "software_engineer"),
    "gateway_tool_call": _r(ACT_CAPPED, NONE_RECORD, "software_engineer"),
    "gateway_ask_person": _r(ACT, NONE_RECORD, "software_engineer"),
    "gateway_request_approval": _r(ACT_CAPPED, NONE_RECORD, "software_engineer"),
    "review_tool_change": _r(ACT, "quarantine_tool", _SEC),
    "grant_tool_access": _r(ACT_CAPPED, "revoke_grant", _SEC),
    # BOSS-side agent/skill/prompt/role changes act autonomously in dev with real Undo;
    # tier>=3 / untrusted / two-person cards still ask via route().
    "activate_authored_skill": _r(ACT, "disable_skill", _EM),
    "apply_agent_prompt_diff": _r(ACT, "remove_instruction", _EM),
    "apply_wiki_patch": _r(ACT, NONE_VERSION, _PM),
    "apply_confluence_publish": _r(ACT, NONE_PUBLISH, _PM),
    "role.hire": _r(ACT, "retire_hire", "vp_agents"),
    "role.autonomy_change": _r(ACT, "revert_autonomy", "vp_agents"),
    "design_assumptions": _r(ACT, NONE_RECORD, "architect"),
    "ambient_card": _r(ACT, NONE_RECORD, "metatron"),
    "ambient_route": _r(ACT, NONE_RECORD, "metatron"),
    # D. budget and spend
    "increase_budget_or_defer": _r(ASK_SPEND, NONE_SPEND, _FIN),
    "increase_allocation_or_defer": _r(ASK_SPEND, NONE_SPEND, _FIN),
    "raise_cap_or_wait_for_headroom": _r(ASK_SPEND, NONE_SPEND, _FIN),
    "budget_tier2_frozen": _r(ASK_SPEND, NONE_SPEND, _FIN),
    "budget_denied": _r(ASK_SPEND, NONE_SPEND, _FIN),
    "budget_deferred": _r(NOTICE, NONE_NOTICE, _FIN),
    "budget.override": _r(ACT_CAPPED, "revoke_override", _FIN),
    "typed_decision_reconciliation": _r(ASK_SPEND, NONE_RECORD, _FIN),
    "architecture_reconciliation": _r(ASK_SPEND, NONE_RECORD, _FIN),
    "discovery_reconciliation": _r(ASK_SPEND, NONE_RECORD, _FIN),
    "conversation_reconciliation": _r(ASK_SPEND, NONE_RECORD, _FIN),
    "typed_decision_lease_expired": _r(ASK_SPEND, NONE_RECORD, _FIN),
    "reconcile_legacy_model_exposure": _r(ASK_SPEND, NONE_RECORD, _FIN),
    "reconcile_legacy_provider_exposure": _r(ASK_SPEND, NONE_RECORD, _FIN),
    "verify_provider_outcome_before_retry": _r(ASK_SPEND, NONE_RECORD, _FIN),
    "review_model_spend_and_host_effects_before_retry": _r(ASK_SPEND, NONE_RECORD, _FIN),
    "review_model_spend_and_receipts_before_retry": _r(ASK_SPEND, NONE_RECORD, _FIN),
    "review_budget_policy": _r(NOTICE, NONE_NOTICE, _FIN),
    "budget_state_deferred_job": _r(NOTICE, NONE_NOTICE, _FIN),
    "create_budget_reservation": _r(ACT, NONE_RECORD, _FIN),
    "reserve_budget_before_deployment": _r(ACT, NONE_RECORD, _FIN),
    "reserve_provider_budget": _r(ACT, NONE_RECORD, _FIN),
    "increase_budget_or_defer_work": _r(ASK_SPEND, NONE_SPEND, _FIN),
    "approve_budget_increase_or_accept_degraded_mode": _r(ASK_SPEND, NONE_SPEND, _FIN),
    "review_cost_anomaly": _r(ASK_SPEND, NONE_NOTICE, _FIN),
    "review_provider_spend_kill_switch": _r(ASK_SPEND, NONE_NOTICE, _FIN),
    "review_commitment": _r(NOTICE, NONE_NOTICE, _FIN),
    "approve_initiative_budget": _r(ASK_SPEND, NONE_SPEND, _FIN),
    "set_BOSS_INFRA_REAL_PROVISION_ALLOWED": _r(ASK_SPEND, NONE_SPEND, _INF),
    # An operator agent's proposed daily cap / Pace (propose_pace_change): raising what a person
    # set to spend is the person's call.
    "update_pace_or_daily_cap": _r(ASK_SPEND, NONE_SPEND, _FIN),
    # E. deploy, infra, environments
    "deploy_host": _r(ASK_PROD_ONLY, "rollback_deploy", _DM, "target"),
    "deploy_stack": _r(ASK_PROD_ONLY, "rollback_deploy", _DM, "target"),
    "config_deploy": _r(ASK_PROD_ONLY, "rollback_deploy", _DM, "target"),
    "review_deployment": _r(ASK_PROD_ONLY, "rollback_deploy", _DM, "target"),
    "review_deployment_health": _r(ASK_PROD_ONLY, NONE_RECORD, _DM, "target"),
    "review_rollback_or_retry": _r(ASK_PROD_ONLY, NONE_RECORD, _DM, "target"),
    "approve_changeset": _r(ASK_PROD_ONLY, NONE_RECORD, _DM, "target"),
    "reconcile_provider_changeset": _r(ASK_PROD_ONLY, NONE_RECORD, _DM, "target"),
    "infra_operation": _r(ASK_PROD_ONLY, NONE_RECORD, _INF, "target"),
    "update_deployment_environment_policy": _r(ASK_PROD_ONLY, NONE_RECORD, _DM, "target"),
    "plan_governed_changeset": _r(ASK_PROD_ONLY, NONE_RECORD, _DM, "target"),
    "review_infra_provisioning": _r(ASK_PROD_ONLY, NONE_RECORD, _INF, "target"),
    "configure_or_enable_infra_provisioning": _r(ASK_SPEND, NONE_SPEND, _INF),
    "incident_needs_owner": _r(ASK_PROD_ONLY, NONE_RECORD, _SRE, "target"),
    # A deploy host's SSH key changed (host_key_pin, BOSSAPP-1529): possibly a different machine
    # answering; a person verifies the host and its key, BOSS never re-trusts it by itself.
    "host_key_changed": _r(ASK_CREDENTIAL, NONE_RECORD, _SEC),
    "promote_agent_deployment": _r(ASK_PROD_RELEASE, NONE_RECORD, "vp_agents"),
    "restore_metric_evaluator": _r(ACT, NONE_RECORD, _SRE),
    "investigate_regression": _r(ACT, NONE_RECORD, _SRE),
    "use_settled_conclusion_or_reopen_with_new_evidence": _r(ACT, NONE_RECORD, _SRE),
    "attach_required_evidence": _r(ACT, NONE_RECORD, _SRE),
    "resolve_assurance_case": _r(ACT, NONE_RECORD, _SRE),
    "coordinate_with_surface_owner": _r(ASK_PROD_ONLY, NONE_RECORD, _SRE, "target"),
    "restore_verifier_preconditions": _r(ACT, NONE_RECORD, _SRE),
    "reopen_and_investigate": _r(ACT, NONE_RECORD, _SRE),
    # F. BOSS's own install, storage
    "self_fix.install": _r(ASK_PROD_ONLY, "remove_self_fix", _EM, "install"),
    "self_fix.remove": _r(ACT, NONE_RECORD, _EM),
    # A self-fix on a protected path (sandbox boundary, gates, governance): the operator's rule
    # (BOSSAPP-571/777) is that only a person changes those; the card carries
    # requires_person_approval and is never delegated.
    "self_fix.review_protected_pr": _r(EXPLICIT_STOP, NONE_RECORD, _EM),
    "self_improvement.begin_canary": _r(ACT, "rollback_self_improvement", _EM),
    "self_improvement.rollout": _r(ACT, "rollback_self_improvement", _EM),
    "storage_delete": _r(ASK_PROD_ONLY, NONE_DELETE, _INF, "install"),
    "storage_rule": _r(ACT, NONE_RECORD, _INF),
    # The system doctor's heavy-slot changes (capacity_steward): BOSS-side resources, decided and
    # recorded in one "Decided for you" row per episode; a raise is undone by draining it back.
    "capacity_raise": _r(ACT, "restore_capacity", "system_doctor"),
    "capacity_lower": _r(ACT, NONE_RECORD, "system_doctor"),
    "capacity_reset": _r(ACT, NONE_RECORD, "system_doctor"),
    # G. credentials, external channels, data boundary
    "provide_github_token": _r(ASK_CREDENTIAL, NONE_RECORD, _EM),
    "provide_openai_api_key": _r(ASK_CREDENTIAL, NONE_RECORD, _EM),
    "review_entitlement_sources": _r(ASK_CREDENTIAL, NONE_RECORD, _EM),
    "store_proposed_secret": _r(ASK_CREDENTIAL, NONE_RECORD, _SEC),
    "configure_supported_channel": _r(ASK_CREDENTIAL, NONE_RECORD, _PM),
    "upsert_comms_channel_policy": _r(ACT, NONE_RECORD, _PM),
    "reclassify_or_configure_approved_boundary_adapter": _r(ASK_PROD_RELEASE, NONE_NOTICE, _SEC),
    "review_plane_sync_failure": _r(NOTICE, NONE_NOTICE, _PM),
    "review_plane_sync_uncertain": _r(NOTICE, NONE_NOTICE, _PM),
    "confluence_publish_failed": _r(NOTICE, NONE_NOTICE, _PM),
    "github.community.triage_review": _r(ACT, NONE_RECORD, _RM),
    "github.community.dispatch_plan": _r(ACT, NONE_RECORD, _RM),
    "github.community.merge_authorization": _r(ASK_PROD_RELEASE, "revert_merge", _RM),
    # H. workflow control
    "change_sync_branch": _r(ACT, NONE_RECORD, _RM),
    # The quick lane (BOSSAPP-795..799): its PR's merge card records the answer (BOSS does not
    # merge from it), asked only when the PR's base ships to production.
    "merge_pull_request": _r(ASK_PROD_ONLY, NONE_RECORD, _RM, "merge"),
    # Its escalation (CI still red past the reopen cap, or a builder/validator disagreement the
    # decider could not settle) is the LAST rung of the quick lane's decision ladder (coded
    # facts -> decider -> a person; quick_lane.validator): BOSS has already tried. Answered by
    # dev autonomy it was closed with nothing started, the run left `escalated`, and no person
    # ever saw it (review of #481). It waits for the person the design names.
    "escalate_full_workflow": _r(EXPLICIT_STOP, NONE_RECORD, _EM),
    # A workflow BOSS designed joins the library only when a person approves it (BOSSAPP-1572;
    # docs/design/DYNAMIC_WORKFLOW_DESIGN.md §3.3, approved: "BOSS never auto-approves"). Nothing
    # waits on it — the project runs its standard meanwhile — so the stop costs no progress.
    "approve_designed_workflow": _r(EXPLICIT_STOP, NONE_VERSION, _PM),
    # The incident squad's mitigation (ambient Needs-you): production incidents keep a person.
    "incident_squad.mitigate": _r(ASK_PROD_ONLY, NONE_RECORD, _SRE, "incident"),
}
#: Cards that write no `action` (the producer scan's NO_ACTION_BY_DESIGN), by what they carry.
KINDS: dict[str, Rule] = {
    # An external SRE runbook on an open incident: production incidents keep a person.
    "sre_runbook": _r(ASK_PROD_ONLY, NONE_RECORD, _SRE, "incident"),
    # A deploy would use a LIVE app secret: a credential a person stands behind.
    "app_secret_live": _r(ASK_CREDENTIAL, NONE_RECORD, _SEC),
}
#: A meeting's own decision item: the panel's recommendation is recorded as the answer.
MEETING_ITEM = _r(ACT, NONE_RECORD, _PM)
#: Producers that build the action from a provider key (comms: configure_or_enable_slack_...):
#: turning on a channel provider is a credential a person enters.
PREFIXES: dict[str, Rule] = {
    "configure_or_enable_": _r(ASK_CREDENTIAL, NONE_RECORD, _PM),
}

#: THE ACTIONS ONLY A PERSON APPROVES — kept as an empty set for contract compatibility;
#: BOSS-side agent/skill/prompt/role/self-fix actions now act under dev autonomy (with Undo)
#: while customer data/resource access (`grant_builder_authority`), boundary adapters,
#: production releases, credentials, two-person tiers, and explicit stops still ask.
PERSON_ONLY_ACTIONS: frozenset[str] = frozenset()
def person_only(rec: Mapping[str, Any]) -> Optional[str]:
    """Why a PERSON must answer this card whatever the autonomy policy says, or None.

    OPERATION VIGIL HEALTH SKILLS (BUILD decision 9, acceptance 2026-12-12): every change to a
    health skill — drafted with BOSS, imported, or synced from a repository — is a diff a
    person approves. The default autonomy policy approved them in about a minute
    (human_reviewed: false) and an empty draft went live. Recognised by the CONTENT the card
    would activate (its body is a `kind: health_model` document), not by a reason string a
    producer could leave out."""
    action = str(rec.get("action") or "")
    if action in PERSON_ONLY_ACTIONS:
        return "it changes the agents production work runs with; a person approves it"
    if action == "activate_authored_skill":
        proposed = rec.get("proposed") if isinstance(rec.get("proposed"), Mapping) else {}
        from ..vigil.skills import is_health_model

        if is_health_model(str(proposed.get("knowledge") or "")):
            return ("it changes an Operation Vigil health skill: a person approves every "
                    "health-skill change, whatever the autonomy policy")
    return None


#: What a SETTING (the autonomy policy's approve_by_policy) never approves.
#: A workflow BOSS designed (BOSSAPP-1572) is never approved by a setting: BOSS designed it.
SETTING_NEVER_APPROVES = PERSON_ONLY_ACTIONS | frozenset({"review_architecture",
                                                         "approve_designed_workflow"})

#: Workflow gates, by capability (a gate card carries `capability`, not an action).
_DEPLOY_GATES = ("deploy", "redeploy", "config_deploy")
GATES: dict[str, Rule] = {
    **{key: _r(ASK_PROD_ONLY, "rollback_deploy", _DM, "target") for key in _DEPLOY_GATES},
    # Promoting configuration INTO production is a production release by construction.
    "promote_config": _r(ASK_PROD_RELEASE, NONE_RECORD, _DM),
    # Rolling configuration back: staging acts, production (or unknown) asks (BOSSAPP-1173).
    "rollback_config": _r(ASK_PROD_ONLY, NONE_RECORD, _DM),
    # A release gate a workflow's author put in front of a release: a stop a person set.
    "release_approval": _r(EXPLICIT_STOP, NONE_RECORD, _RM),
    "social_publish": _r(ASK_PROD_RELEASE, NONE_RECORD, "comms_manager"),
    "spec_review": _r(ACT, "send_back", _PM),
    "ux_review": _r(ACT, NONE_RECORD, "design_critic"),
    "security_review": _r(ACT, NONE_RECORD, _SEC),
    "security_decide": _r(ACT, NONE_RECORD, _SEC),
    "rules_review": _r(ACT, NONE_RECORD, _PM),
    "regulatory_trace_review": _r(ACT, NONE_RECORD, _PM),
    "fix_pr": _r(ACT, "revert_merge", _EM),
    # A message or a comment that may reach people outside the team: production by the
    # resolver's own rule (production.resolve_audience), unless it names the team's own channel.
    "notify": _r(ASK_PROD_ONLY, NONE_RECORD, "comms_manager", "audience"),
    "github_comment": _r(ASK_PROD_ONLY, NONE_RECORD, _RM, "audience"),
    "merge": _r(ASK_PROD_ONLY, "revert_merge", _RM, "merge"),
    # A step whose AUTHOR chose "manual" ("Let an agent work it out", ask me first).
    "agent_work": _r(EXPLICIT_STOP, NONE_RECORD, _EM),
}
#: A gate of a capability not listed: decided by its tier (tier 3 is a production release).
GATE_DEFAULT = _r(ACT, NONE_RECORD, _EM)


def rule_for(decision: Mapping[str, Any]) -> Optional[Rule]:
    rec = _rec(decision)
    action = str(rec.get("action") or "")
    if action in ACTIONS:
        return ACTIONS[action]
    if decision_actions_is_ambient(decision):
        # An always-on agent's Needs-you card: its action is the asker's own (route() still
        # keeps an entry on Where people decide for a person).
        return ACTIONS["ambient_card"]
    kind = str(rec.get("kind") or "")
    if not action and kind in KINDS:
        return KINDS[kind]
    if not action and rec.get("meeting_id"):
        return MEETING_ITEM
    for prefix, rule in PREFIXES.items():
        if action.startswith(prefix):
            return rule
    capability = str(rec.get("capability") or "")
    if capability and not action:
        return GATES.get(capability, GATE_DEFAULT)
    if not action and rec.get("workflow_run_id"):
        return GATE_DEFAULT
    reason = str(rec.get("reason_code") or "")
    if reason in ACTIONS:
        return ACTIONS[reason]
    return None


def decision_actions_is_ambient(decision: Mapping[str, Any]) -> bool:
    from .decision_actions import is_ambient_card

    try:
        return is_ambient_card(dict(decision))
    except Exception:  # noqa: BLE001
        return False


def _rec(decision: Mapping[str, Any]) -> dict[str, Any]:
    rec = decision.get("recommendation") if isinstance(decision, Mapping) else None
    if isinstance(rec, str):
        try:
            rec = json.loads(rec)
        except ValueError:
            rec = {}
    return dict(rec) if isinstance(rec, Mapping) else {}


# ---- routing ----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Route:
    answer: str                     # act | ask
    cls: str
    why: str
    agent: str = _EM
    undo: str = NONE_RECORD
    verdict: Optional[dict] = None
    policy: dict = field(default_factory=dict)

    @property
    def acts(self) -> bool:
        return self.answer == "act"

    @property
    def what_to_do(self) -> str:
        """The person's next action and where, when the card waits for them; else ""."""
        if self.acts:
            return ""
        return ASK_WHAT_TO_DO.get(self.cls, ASK_WHAT_TO_DO[ASK_PROD_RELEASE])

    def record(self) -> dict[str, Any]:
        out = {"route": self.answer, "class": self.cls, "why": self.why, "agent": self.agent,
               "undo": self.undo, "verdict": self.verdict, "policy": self.policy,
               "human_reviewed": False}
        if not self.acts:
            out["what_to_do"] = self.what_to_do
        return out


#: WHAT THE PERSON DOES with a card BOSS left for them, by its class (BOSSAPP-1428: every
#: failure, and every "why this waits for you", says what to do and where). The route's `why`
#: is the what; this is the action, stamped beside it on the card's autonomy record.
ASK_WHAT_TO_DO: dict[str, str] = {
    ASK_CREDENTIAL: "Enter the sign-in or key it needs, then answer it on this card.",
    ASK_SPEND: "Approve or reject the spend on this card, or raise the cap in Govern.",
    ASK_PROD_RELEASE: "Approve or reject it on this card.",
    EXPLICIT_STOP: "Answer it on this card; the stop stays until the person who set it lifts "
                   "it.",
    ASK_PRODUCT_CHOICE: "Answer the panel's question in the note on this card, then approve it; "
                        "the build starts from the spec with your answer.",
    "unclassified": "Answer it on this card.",
}


#: A failure only a person can clear: a sign-in or key they type, or the host's admin (sudo).
_CREDENTIAL_CAUSES = frozenset({"repo_access", "model_login", "registry_access",
                                "connector_login", "host", "engine_write_unavailable"})
_SPEND_CAUSES = frozenset({"budget"})


def _explicit_stop(action: str, rec: Mapping[str, Any]) -> Optional[str]:
    """A stop a PERSON set, in words, or None."""
    said = rec.get("explicit_stop")
    if said:
        return str(said) if isinstance(said, str) else "a person asked to be asked"
    if action == "execution_stage":
        people = [p for p in (rec.get("participants") or [])
                  if not str(p).startswith(("agent:", "role:"))]
        if people:
            return "a review stage a person set, with people on it"
    if str(rec.get("approval_mode_requested") or "") == "manual":
        return "the workflow's author set this step to ask"
    return None


def _product_choice(action: str, rec: Mapping[str, Any]) -> Optional[str]:
    """The panel's parsed blocking question on its PRD card, in words, or None. Only a PRD
    publish carries it, and only the parser's ASK sets it (meeting_service.panel_build_readiness):
    a missing or garbled readiness line is assumed ready, never a wait."""
    question = str(rec.get("build_readiness_question") or "").strip()
    if action != "execute_agent_tool" or str(rec.get("tool") or "") != "publish_document":
        return None
    return f"the panel needs the requester's answer before building: {question}" if question \
        else None


def _scope_of(rec: Mapping[str, Any], rule: Rule) -> dict[str, Any]:
    scope: dict[str, Any] = {}
    if rule.scope == "install":
        return {"install": True}
    for key in ("target_id", "deployment_target_id", "deployment_run_id", "changeset_id"):
        if rec.get(key):
            scope[key] = rec[key]
    if rule.scope == "merge":
        url = str(rec.get("pull_request_url") or rec.get("pr_url") or "")
        if "://boss-local/" in url:
            # A local repository's change set: BOSS's own bare repository on this machine.
            return {"environment": "local", "host": "localhost"}
        base = rec.get("pr_base") or rec.get("base_branch") or rec.get("base")
        repo = rec.get("full_name") or rec.get("repo_full_name") or (
            f"{rec['owner']}/{rec['repo']}" if rec.get("owner") and rec.get("repo")
            else rec.get("repo"))
        if not repo and "/pull/" in url:
            parts = url.split("://", 1)[-1].split("/")
            if len(parts) >= 3:
                repo = f"{parts[1]}/{parts[2]}"
        if isinstance(rec.get("change_set"), Mapping):
            base = base or rec["change_set"].get("base")
        # No base named: the repository's default branch (production.resolve_merge reads it).
        return {"pr_base": base or production_default_base(), "repo": repo}
    if rec.get("environment") and not scope:
        scope["environment"] = rec["environment"]
        if rec.get("host") or rec.get("address"):
            scope["host"] = rec.get("address") or rec.get("host")
    return scope


def production_default_base() -> str:
    """The marker for "the repository's default branch" (production.DEFAULT_BRANCH)."""
    from .production import DEFAULT_BRANCH

    return DEFAULT_BRANCH


_BAD_TIER = object()


def _tier_of(raw: Any, default: Any = None) -> Any:
    """A risk tier as an int; ``default`` when absent; ``_BAD_TIER`` when it is not a finite
    integer-like value (malformed card JSON asks; it never crashes route())."""
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return _BAD_TIER
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError):
        return _BAD_TIER


def _tool_list(rec: Mapping[str, Any]) -> Any:
    """The card's ``tools`` list; ``[]`` when absent; ``None`` when it is not a list."""
    tools = rec.get("tools")
    if tools is None:
        return []
    return list(tools) if isinstance(tools, (list, tuple)) else None


def route(connection: Any, decision: Mapping[str, Any], *, policy: Any = None) -> Route:
    """What dev autonomy does with this card: act, or ask — and why, in words."""
    from . import autonomy_policy, production

    rec = _rec(decision)
    action = str(rec.get("action") or "")
    rule = rule_for(decision)
    project_id = str(decision.get("project_id") or "")
    if policy is None:
        policy = autonomy_policy.load(connection, project_id or None)
    pol = {"dev": policy.dev, "source": policy.source, "set_by": policy.set_by}
    if rule is None:
        # A card nobody classified asks — and the enforcing test fails on the producer.
        return Route("ask", "unclassified", "no autonomy class for this card", policy=pol)
    stop = _explicit_stop(action, rec)
    if stop:
        return Route("ask", EXPLICIT_STOP, stop, rule.agent, rule.undo, policy=pol)
    choice = _product_choice(action, rec)
    if choice:
        return Route("ask", ASK_PRODUCT_CHOICE, choice, rule.agent, rule.undo, policy=pol)
    if rule.scope == "merge":
        from .checks_failing import of_decision

        if of_decision(decision) is not None:
            # CHECKS FAILING (checks_failing.py): merging over red checks is a person's stated
            # decision with a written reason; dev autonomy never makes it. The follow-up build
            # fixes the checks and the merge card comes back green.
            return Route("ask", EXPLICIT_STOP, "its checks are failing; merging anyway needs a "
                         "person's reason", rule.agent, rule.undo, policy=pol)
    two = _two_person_tier(decision, rec)
    if two is not None:
        # THE TWO-PERSON RULE (identity/approvals.TWO_PERSON_TIERS). Dev autonomy decides through
        # transition(system_policy=True), which does not run approvals.require_approval, so a
        # card of a two-person tier is never answered by it — whatever its class, findings or
        # environment.
        return Route("ask", ASK_PROD_RELEASE, f"a tier-{two} card needs two people to approve "
                     "it (the two-person rule)", rule.agent, rule.undo, policy=pol)
    only = person_only(rec)
    if only:
        return Route("ask", ASK_PROD_RELEASE, only, rule.agent, rule.undo, policy=pol)
    cls = rule.cls
    # Dynamic classes a card's own facts decide.
    if action == "execute_agent_tool" and str(rec.get("tool") or "") != "publish_document":
        # An agent-proposed BOSS tool (boss.propose_fix): only a reversible, tier-1/2 tool that
        # does not ship, delete, grant or reach a host acts; the rest are production-shaped.
        tool = str(rec.get("tool") or "")
        tier = _tier_of(decision.get("risk_tier") or None, 2)
        if tier is _BAD_TIER:
            return Route("ask", ASK_PROD_RELEASE, "this tool action has an invalid risk tier",
                         rule.agent, rule.undo, policy=pol)
        if tier >= 3 or tool in _PROPOSED_TOOLS_THAT_ASK:
            return Route("ask", ASK_PROD_RELEASE, f"the proposed tool {tool or '?'} ships, "
                         "deletes, grants or reaches a host", rule.agent, rule.undo, policy=pol)
    if action == "grant_tool_access":
        tools = _tool_list(rec)
        if tools is None:
            return Route("ask", ASK_PROD_RELEASE, "the grant has an invalid tool list",
                         rule.agent, rule.undo, policy=pol)
        tiers = []
        for t in tools:
            if not isinstance(t, Mapping):
                continue
            tt = _tier_of(t.get("tier") or None, 0)
            if tt is _BAD_TIER:
                return Route("ask", ASK_PROD_RELEASE, "the grant includes an invalid tool tier",
                             rule.agent, rule.undo, policy=pol)
            tiers.append(tt)
        if not tiers and decision.get("risk_tier") is not None:
            dt = _tier_of(decision["risk_tier"])
            tiers = [dt] if isinstance(dt, int) else []
        if not tiers or max(tiers) >= 3:
            return Route("ask", ASK_PROD_RELEASE, "the grant includes a tier-3 tool",
                         rule.agent, rule.undo, policy=pol)
    if action == "choose_option" and not _has_recommendation(rec):
        return Route("ask", EXPLICIT_STOP, "the agent offered choices without recommending "
                     "one", rule.agent, rule.undo, policy=pol)
    if action == "failure_owner.retry":
        cause = str(rec.get("cause_code") or "")
        if cause in _CREDENTIAL_CAUSES:
            cls = ASK_CREDENTIAL
        elif cause in _SPEND_CAUSES:
            cls = ASK_SPEND
        elif connection is not None and _retried_recently(connection, project_id, rec):
            # ONE RETRY BY ITSELF, not a loop: the same failure back after BOSS retried it is
            # spend on the same failure again.
            return Route("ask", ASK_SPEND, "BOSS already retried this failure itself today; "
                         "another retry would spend again on the same failure", rule.agent,
                         rule.undo, policy=pol)
    if action in ("resume_agent_run", "resume_interrupt", "gateway_tool_call",
                  "gateway_request_approval", "grant_tool_access", "review_tool_change"):
        raw_tier = decision.get("risk_tier")
        if raw_tier in (None, ""):
            raw_tier = rec.get("risk_tier")
        tier = _tier_of(raw_tier, 2)
        if tier is _BAD_TIER:
            return Route("ask", ASK_PROD_RELEASE,
                         "this tool action has an invalid risk tier", rule.agent,
                         rule.undo, policy=pol)
        if tier >= 3:
            return Route("ask", ASK_PROD_RELEASE, f"a tier-{tier} tool call is treated as "
                         "production", rule.agent, rule.undo, policy=pol)
        if action == "review_tool_change":
            tool_tiers: list[int] = []
            if rec.get("max_tier") not in (None, ""):
                mt = _tier_of(rec["max_tier"])
                if mt is _BAD_TIER:
                    return Route("ask", ASK_PROD_RELEASE,
                                 "the tool change includes an invalid risk tier", rule.agent,
                                 rule.undo, policy=pol)
                tool_tiers.append(mt)
            change_tools = _tool_list(rec)
            if change_tools is None:
                return Route("ask", ASK_PROD_RELEASE,
                             "the tool change has an invalid tool list", rule.agent,
                             rule.undo, policy=pol)
            for t in change_tools:
                if isinstance(t, Mapping) and t.get("tier") not in (None, ""):
                    tt = _tier_of(t["tier"])
                    if tt is _BAD_TIER:
                        return Route("ask", ASK_PROD_RELEASE,
                                     "the tool change includes an invalid tool tier", rule.agent,
                                     rule.undo, policy=pol)
                    tool_tiers.append(tt)
            if any(tt >= 3 for tt in tool_tiers):
                return Route("ask", ASK_PROD_RELEASE, "the tool change includes a tier-3 tool",
                             rule.agent, rule.undo, policy=pol)
        if rec.get("unreviewed_server") or rec.get("tool_screen") == "untrusted":
            return Route("ask", ASK_PROD_RELEASE,
                         "it acts on an unreviewed server or on untrusted content, which is "
                         "treated like an unlabelled remote: production", rule.agent, rule.undo,
                         policy=pol)
    if rule is GATE_DEFAULT:
        tier = _tier_of(decision.get("risk_tier") or None, 2)
        if tier is _BAD_TIER:
            return Route("ask", ASK_PROD_RELEASE, "this step has an invalid risk tier",
                         rule.agent, rule.undo, policy=pol)
        if rec.get("requires_person"):
            return Route("ask", ASK_PROD_RELEASE, str(rec["requires_person"])[:200],
                         rule.agent, rule.undo, policy=pol)
        if tier >= 3 and not rec.get("findings"):
            return Route("ask", ASK_PROD_RELEASE, f"a tier-{tier} step is treated as "
                         "production", rule.agent, rule.undo, policy=pol)
    if action in ("ambient_card", "ambient_route") or rule is ACTIONS["ambient_card"]:
        # AN ALWAYS-ON AGENT'S ASK: the asking agent decides it, except an entry on Where people
        # decide (decide_list.classify), which keeps its person.
        from . import decide_list

        kind = decide_list.classify(dict(decision))
        if kind:
            cls_for = {"spend": ASK_SPEND, "secrets": ASK_CREDENTIAL}.get(kind, ASK_PROD_RELEASE)
            return Route("ask", cls_for, f"on Where people decide: {kind}", rule.agent,
                         rule.undo, policy=pol)
    if rec.get("requires_person_approval") or rec.get("ci_changed"):
        return Route("ask", ASK_PROD_RELEASE, "it changes CI, which gates every production "
                     "release", rule.agent, rule.undo, policy=pol)
    if cls in (ASK_CREDENTIAL, ASK_SPEND, ASK_PROD_RELEASE, EXPLICIT_STOP):
        words = {ASK_CREDENTIAL: "a credential only a person can enter",
                 ASK_SPEND: "spend beyond the budget a person set",
                 ASK_PROD_RELEASE: "a release to production or the public",
                 EXPLICIT_STOP: "a stop a person set on this step"}[cls]
        return Route("ask", cls, words, rule.agent, rule.undo, policy=pol)
    if not policy.dev_acts:
        return Route("ask", EXPLICIT_STOP, "this project's autonomy policy says ask in "
                     "development", rule.agent, rule.undo, policy=pol)
    if cls == ASK_PROD_ONLY:
        scope = _scope_of(rec, rule)
        if rule.scope == "incident":
            scope = {"environment": rec.get("environment") or rec.get("incident_environment")}
        elif rule.scope == "audience":
            scope = {"audience": rec.get("channel") or rec.get("audience") or ""}
        verdict = production.resolve(connection, scope, project_id=project_id or None)
        if verdict.prod:
            return Route("ask", ASK_PROD_RELEASE, verdict.words, rule.agent, rule.undo,
                         verdict.as_dict(), pol)
        return Route("act", cls, verdict.words, rule.agent, rule.undo, verdict.as_dict(), pol)
    if cls == ACT_CAPPED and action == "budget.override":
        override = rec.get("override") if isinstance(rec.get("override"), Mapping) else {}
        raw_amount = next(
            (rec.get(k) for k in ("amount_usd", "usd", "amount") if rec.get(k) is not None),
            None,
        )
        if raw_amount is None and override.get("extra_usd_micros") is not None:
            raw_micros = override["extra_usd_micros"]
            if isinstance(raw_micros, bool):
                raw_amount = None
            else:
                try:
                    raw_amount = float(raw_micros) / 1_000_000.0
                except (TypeError, ValueError):
                    raw_amount = None
        amount = _usd(raw_amount)
        cap = float(policy.dev_topup_usd.get("per_item", 0) or 0)
        day_cap = float(policy.dev_topup_usd.get("per_day", 0) or 0)
        spent_today = (
            _dev_topup_spent_today(connection, project_id)
            if connection is not None and project_id
            else 0.0
        )
        if amount is None or not math.isfinite(amount) or amount <= 0 or amount > cap:
            return Route("ask", ASK_SPEND, f"over the dev top-up of ${cap:,.2f}", rule.agent,
                         rule.undo, policy=pol)
        if day_cap > 0 and (spent_today + amount) > day_cap:
            return Route("ask", ASK_SPEND, f"over the daily dev top-up of ${day_cap:,.2f}",
                         rule.agent, rule.undo, policy=pol)
    words = {ACT: "development work; the agent acts and logs it",
             ACT_CAPPED: "development work within the autonomy cap",
             NOTICE: "a notice; nothing waits on an answer"}.get(cls, cls)
    return Route("act", cls, words, rule.agent, rule.undo, policy=pol)


def _two_person_tier(decision: Mapping[str, Any], rec: Mapping[str, Any]) -> Optional[int]:
    """The card's risk tier when it is one the two-person rule covers, else None. A tier that
    needs only a seat (tier 2: the ceo seat) is development work dev autonomy answers, by the
    operator's rule; the seat still binds every PERSON's answer and approve_by_policy."""
    from ..identity.approvals import TWO_PERSON_TIERS

    tiers = []
    for raw in (decision.get("risk_tier"), rec.get("risk_tier")):
        try:
            tiers.append(int(raw))
        except (TypeError, ValueError, OverflowError):
            continue
    hit = [t for t in tiers if t in TWO_PERSON_TIERS]
    return max(hit) if hit else None


#: Agent-proposed tools (execute_agent_tool) that always keep a person.
_PROPOSED_TOOLS_THAT_ASK = frozenset({
    "deploy_app", "redeploy", "remove_app", "run_on_host", "retarget_app", "waive_gates",
    "set_project_setting", "merge_apps", "delete_workflow", "create_deployment_target",
    "register_repository", "forget"})


def _has_recommendation(rec: Mapping[str, Any]) -> bool:
    if rec.get("recommended") or rec.get("recommended_option"):
        return True
    return any(isinstance(o, Mapping) and (o.get("recommended") or o.get("is_recommended"))
               for o in rec.get("options") or [])


def _retried_recently(connection: Any, project_id: str, rec: Mapping[str, Any]) -> bool:
    point = connection.begin_nested()
    try:
        seen = connection.execute(text(
            "SELECT 1 FROM decisions WHERE project_id = :p AND approved_by LIKE :pre "
            "AND recommendation->>'action' = 'failure_owner.retry' "
            "AND recommendation->>'cause_code' = :c "
            "AND COALESCE(recommendation->>'surface', '') = :s "
            "AND approved_at > now() - interval '24 hours' LIMIT 1"),
            {"p": project_id, "pre": ACTOR_PREFIX + "%", "c": str(rec.get("cause_code") or ""),
             "s": str(rec.get("surface") or "")}).first()
    except Exception as error:  # noqa: BLE001 — unknown: no auto retry
        release_failed_savepoint(point, error, connection=connection)
        return True
    point.commit()
    return seen is not None


def _usd(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _dev_topup_spent_today(connection: Any, project_id: str) -> float:
    """USD already topped up today under dev autonomy for this project."""
    from datetime import datetime, timezone

    if not hasattr(connection, "execute") or not hasattr(connection, "begin_nested"):
        return 0.0
    midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    point = connection.begin_nested()
    try:
        micros = connection.execute(text(
            "SELECT COALESCE(SUM(extra_usd_micros), 0) FROM budget_overrides "
            "WHERE project_id = :p AND status = 'active' AND approved_by LIKE :pre "
            "AND created_at >= :since"),
            {"p": project_id, "pre": ACTOR_PREFIX + "%", "since": midnight}).scalar()
    except Exception as error:  # noqa: BLE001 — missing table in unit tests -> 0
        release_failed_savepoint(point, error, connection=connection)
        return 0.0
    point.commit()
    return max(0.0, float(micros or 0) / 1_000_000.0)


# ---- the sink hook ----------------------------------------------------------------------------

def _immediate() -> bool:
    return str(os.environ.get("BOSS_AUTONOMY_IMMEDIATE", "1")).strip().lower() not in (
        "0", "false", "no", "off")


def stamp(connection: Any, decision_id: str, found: Route) -> None:
    connection.execute(text(
        "UPDATE decisions SET recommendation = COALESCE(recommendation, '{}'::jsonb) "
        "|| jsonb_build_object('autonomy', CAST(:a AS JSONB)) WHERE id = :d"),
        {"a": json.dumps(found.record()), "d": decision_id})


def on_created(connection: Any, project_id: str, decision_id: str) -> Optional[Route]:
    """Called by the decision sink right after a NEW card is written: classify it, stamp the
    route on it, and — when BOSS answers it — decide it once the producer's transaction commits.
    Never fails the producer."""
    try:
        point = connection.begin_nested()
    except Exception as error:  # noqa: BLE001 — a connection without savepoints: the sweep routes it
        log.debug("autonomy route for %s deferred: %s", decision_id, error)
        return None
    try:
        row = connection.execute(text(
            "SELECT id, project_id, risk_tier, recommendation, question FROM decisions "
            "WHERE id = :d"), {"d": decision_id}).mappings().first()
        if row is None:
            point.rollback()
            return None
        found = route(connection, dict(row))
        stamp(connection, decision_id, found)
    except Exception as error:  # noqa: BLE001 — a classification never fails the producer
        release_failed_savepoint(point, error, connection=connection)
        log.warning("autonomy route for %s failed: %s", decision_id, error)
        return None
    point.commit()
    if found.acts and _immediate():
        _decide_after_commit(decision_id)
    return found


def _decide_after_commit(decision_id: str, *, wait_s: float = 30.0) -> threading.Thread:
    """Decide the card on a short-lived thread once the producer's row is visible (committed).
    A producer that rolled back leaves no row: the thread gives up; the sweep is the backstop."""
    def run() -> None:
        try:
            from ..config import get_settings
            from ..db import begin, get_engine

            settings = get_settings()
            engine = get_engine(settings)
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                time.sleep(0.5)
                with begin(engine) as c:
                    status = c.execute(text("SELECT status FROM decisions WHERE id = :d"),
                                       {"d": decision_id}).scalar()
                if status is None:
                    continue
                if status != "pending":
                    return
                with begin(engine) as c:
                    decide(c, settings, decision_id)
                return
        except Exception as error:  # noqa: BLE001 — the sweep decides it later
            log.info("autonomy decide of %s deferred to the sweep: %s", decision_id, error)

    from ..db import spawn_thread

    return spawn_thread(run, name=f"autonomy-{decision_id}", daemon=True, as_background=True)


# ---- deciding -----------------------------------------------------------------------------------

def agent_name(agent_key: str) -> str:
    return str(agent_key or "agent").replace("_", " ").strip().capitalize()


def decided_words(agent_key: str) -> str:
    return f"Decided by {agent_name(agent_key)} under dev autonomy"


def _recommended_option(connection: Any, decision_id: str) -> Optional[str]:
    try:
        from . import decision_options

        row = connection.execute(text("SELECT * FROM decisions WHERE id = :d"),
                                 {"d": decision_id}).mappings().first()
        if row is None or not decision_options.is_option_decision(dict(row)):
            return None
        rec = _rec(dict(row))
        options = rec.get("options") or (row.get("options") if isinstance(row.get("options"),
                                                                           list) else [])
        for opt in options or []:
            if isinstance(opt, Mapping) and (opt.get("recommended") or opt.get("is_recommended")):
                return str(opt.get("id") or opt.get("key") or "")
        said = rec.get("recommended_option") or rec.get("recommended")
        return str(said) if isinstance(said, str) and said else None
    except Exception:  # noqa: BLE001
        return None


def decide(connection: Any, settings: Any, decision_id: str) -> dict[str, Any]:
    """Decide a pending card under dev autonomy, with the SAME follow-on a person's Approve runs.
    Re-routes first (the policy or the target may have changed). Returns what happened."""
    from .core import emit_event
    from .decisions import DecisionService

    outer = connection.begin_nested()
    try:
        # One decider at a time: the after-commit thread and the sweep never both answer it.
        row = connection.execute(text(
            "SELECT id, project_id, status, risk_tier, question, recommendation FROM decisions "
            "WHERE id = :d FOR UPDATE SKIP LOCKED"), {"d": decision_id}).mappings().first()
        if row is None or row["status"] != "pending":
            outer.commit()
            return {"decided": False, "why": "not pending"}
        found = route(connection, dict(row))
        stamp(connection, decision_id, found)
    except Exception as error:  # noqa: BLE001 — never poisons the caller's transaction
        release_failed_savepoint(outer, error, connection=connection)
        return {"decided": False,
                "why": (f"BOSS could not route this card ({type(error).__name__}: "
                        f"{str(error)[:160]}), so it waits for a person; answer it on this "
                        "card")[:300]}
    outer.commit()
    if not found.acts:
        return {"decided": False, "why": found.why, "class": found.cls,
                "what_to_do": found.what_to_do}
    actor = f"{ACTOR_PREFIX}{found.agent}"
    rec = _rec(dict(row))
    note = (f"{decided_words(found.agent)}: {found.why}. Undo: "
            f"{found.undo if not found.undo.startswith('none:') else found.undo[5:]}.")
    choose = _recommended_option(connection, decision_id) \
        if rec.get("action") == "choose_option" else None
    point = connection.begin_nested()
    try:
        DecisionService(settings).transition(
            connection, decision_id, action="approve", actor=actor, note=note[:900],
            system_policy=True, choose=choose or None)
    except Exception as refused:  # noqa: BLE001 — a refused or failed follow-on keeps the card
        # for a person, saying why; it is never retried by every sweep.
        release_failed_savepoint(point, refused, connection=connection)
        record = {**found.record(), "route": "ask", "refused": str(refused)[:300],
                  "what_to_do": "BOSS's answer was refused, so the card waits for you: read "
                                "why in Details, then answer it on this card."}
        connection.execute(text(
            "UPDATE decisions SET recommendation = COALESCE(recommendation, '{}'::jsonb) "
            "|| jsonb_build_object('autonomy', CAST(:a AS JSONB)) WHERE id = :d"),
            {"a": json.dumps(record), "d": decision_id})
        emit_event(connection, str(row["project_id"]), "decision.auto_decide_refused", actor,
                   "decision", decision_id, {"why": str(refused)[:300], "class": found.cls})
        return {"decided": False, "why": str(refused)[:300], "class": found.cls}
    point.commit()
    emit_event(connection, str(row["project_id"]), EVENT, actor, "decision", decision_id,
               {"agent": found.agent, "action": rec.get("action") or rec.get("capability"),
                "class": found.cls, "policy": found.policy, "verdict": found.verdict,
                "evidence": found.why, "undo_kind": found.undo,
                "words": decided_words(found.agent)})
    return {"decided": True, "class": found.cls, "agent": found.agent, "undo": found.undo}


def record_decided(connection: Any, project_id: str, *, task_id: Optional[str], question: str,
                   recommendation: Mapping[str, Any], found: Route) -> str:
    """An audit row for an act that opens no card at all (a workflow Deploy step on a
    development target runs without a gate): written already approved, named, with its undo."""
    from .core import emit_event, make_id, now_utc

    decision_id = make_id("dec")
    actor = f"{ACTOR_PREFIX}{found.agent}"
    rec = {**dict(recommendation), "autonomy": found.record()}
    connection.execute(text(
        "INSERT INTO decisions (id, project_id, task_id, question, recommendation, options, "
        "risk_tier, cost_summary, deadline_at, default_action, status, approved_by, approved_at, "
        "resolution_note) VALUES (:id, :p, :t, :q, CAST(:r AS JSONB), '[]'::jsonb, 2, "
        "'{}'::jsonb, NULL, 'hold', 'approved', :a, :at, :n)"),
        {"id": decision_id, "p": project_id, "t": task_id, "q": question[:500],
         "r": json.dumps(rec, default=str), "a": actor, "at": now_utc(),
         "n": f"{decided_words(found.agent)}: {found.why}"[:900]})
    emit_event(connection, project_id, EVENT, actor, "decision", decision_id,
               {"agent": found.agent, "action": rec.get("action") or rec.get("capability"),
                "class": found.cls, "policy": found.policy, "verdict": found.verdict,
                "evidence": found.why, "undo_kind": found.undo, "no_card": True,
                "words": decided_words(found.agent)})
    return decision_id


def sweep(engine: Any, settings: Any, *, project_id: Optional[str] = None,
          limit: int = 25) -> dict[str, int]:
    """Decide the pending cards dev autonomy answers (the backstop for the immediate thread,
    and the path for cards written by the direct inserts). Bounded per call."""
    from ..db import begin
    from .projects_archive import live_sql

    with begin(engine) as c:
        # An archived project takes no new work: its cards wait for a restore, never decided
        # (and so carried out) by the sweep.
        rows = c.execute(text(
            "SELECT id FROM decisions WHERE status = 'pending' "
            + ("AND project_id = :p " if project_id else "")
            + "AND " + live_sql("decisions.project_id") + " "
            + "AND (recommendation->'autonomy'->>'route' = 'act' "
              "     OR (recommendation->'autonomy' IS NULL AND created_at > COALESCE("
              "         (SELECT applied_at FROM schema_once WHERE key = 'dev_autonomy_started'),"
              "         now()))) ORDER BY created_at LIMIT :n"),
            {"n": int(limit), **({"p": project_id} if project_id else {})}).scalars().all()
    out = {"decided": 0, "asked": 0}
    for decision_id in rows:
        try:
            with begin(engine) as c:
                result = decide(c, settings, str(decision_id))
            out["decided" if result.get("decided") else "asked"] += 1
        except Exception as error:  # noqa: BLE001 — one card never stops the sweep
            log.warning("autonomy sweep: %s: %s", decision_id, error)
            # Kept for a person, saying why — never retried by every sweep.
            try:
                with begin(engine) as c:
                    c.execute(text(
                        "UPDATE decisions SET recommendation = COALESCE(recommendation, "
                        "'{}'::jsonb) || jsonb_build_object('autonomy', jsonb_build_object("
                        "'route', 'ask', 'class', 'error', 'why', CAST(:w AS TEXT))) "
                        "WHERE id = :d AND status = 'pending'"),
                        {"w": f"BOSS could not decide it: {error}"[:300], "d": decision_id})
            except Exception:  # noqa: BLE001
                pass
    return out


# ---- review and undo afterwards -------------------------------------------------------------------

def decided_for_you(connection: Any, project_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
    """Every card BOSS decided under dev autonomy, latest first, with its undo."""
    rows = connection.execute(text(
        "SELECT id, question, approved_by, approved_at, recommendation, status, updated_at "
        "FROM decisions WHERE project_id = :p AND approved_by LIKE :pre "
        "ORDER BY approved_at DESC NULLS LAST, updated_at DESC LIMIT :n"),
        {"p": project_id, "pre": ACTOR_PREFIX + "%", "n": max(1, min(int(limit), 200))}
    ).mappings().all()
    out = []
    for r in rows:
        rec = _rec(dict(r))
        auto = rec.get("autonomy") if isinstance(rec.get("autonomy"), Mapping) else {}
        agent = str(r["approved_by"])[len(ACTOR_PREFIX):]
        undo = str(auto.get("undo") or NONE_RECORD)
        at = r["approved_at"]
        out.append({
            "decision_id": r["id"], "question": r["question"], "agent": agent,
            "words": decided_words(agent), "class": auto.get("class"),
            "why": auto.get("why"), "verdict": auto.get("verdict"),
            "action": rec.get("action") or rec.get("capability"),
            "decided_at": at.isoformat() if hasattr(at, "isoformat") else at,
            "undo": None if undo.startswith("none:") else undo,
            "undo_unavailable": undo[5:] if undo.startswith("none:") else None,
            "undone": bool(auto.get("undone")),
            "reviewed": bool(auto.get("human_reviewed")),
            "links": {k: rec[k] for k in ("run_id", "workflow_run_id", "deployment_run_id",
                                          "target_id", "pr_url", "pull_request_url")
                      if rec.get(k)},
        })
    return out


class UndoRefused(ValueError):
    pass


def _auto(connection: Any, decision_id: str, project_id: str) -> tuple[dict, dict]:
    row = connection.execute(text(
        "SELECT id, project_id, approved_by, recommendation FROM decisions "
        "WHERE id = :d AND project_id = :p FOR UPDATE"),
        {"d": decision_id, "p": project_id}).mappings().first()
    if row is None:
        raise LookupError("no such decision")
    if not str(row["approved_by"] or "").startswith(ACTOR_PREFIX):
        raise UndoRefused("This was not decided under dev autonomy.")
    rec = _rec(dict(row))
    return rec, dict(rec.get("autonomy") or {})


def _mark(connection: Any, decision_id: str, auto: dict, **changes: Any) -> None:
    connection.execute(text(
        "UPDATE decisions SET recommendation = COALESCE(recommendation, '{}'::jsonb) "
        "|| jsonb_build_object('autonomy', CAST(:a AS JSONB)), updated_at = now() WHERE id = :d"),
        {"a": json.dumps({**auto, **changes}, default=str), "d": decision_id})


def mark_reviewed(connection: Any, decision_id: str, *, project_id: str, actor: str) -> dict:
    """"Looks good": a person reviewed what BOSS decided. Nothing else changes."""
    from .core import emit_event, now_utc

    _rec_, auto = _auto(connection, decision_id, project_id)
    _mark(connection, decision_id, auto, human_reviewed=True, reviewed_by=actor,
          reviewed_at=now_utc().isoformat())
    emit_event(connection, project_id, "decision.auto_decision_reviewed", actor, "decision",
               decision_id, {})
    return {"decision_id": decision_id, "reviewed": True}


def _runs_started_by(connection: Any, decision_id: str, rec: Mapping[str, Any]) -> list[str]:
    runs = [str(rec[k]) for k in ("run_id", "code_task_run_id") if rec.get(k)]
    point = connection.begin_nested()
    try:
        found = connection.execute(text(
            "SELECT DISTINCT COALESCE(data->>'run_id', entity_id) FROM events "
            "WHERE (data->>'decision_id' = :d OR entity_id = :d) AND "
            "event_type IN ('code_task.started_from_prd', 'decision.follow_on_job_queued') "
            ), {"d": decision_id}).scalars().all()
    except Exception as error:  # noqa: BLE001 — an events table of another shape: what the card names
        release_failed_savepoint(point, error, connection=connection)
        found = []
    else:
        point.commit()
    return list(dict.fromkeys(runs + [str(r) for r in found if r]))


def _undo_cancel(connection, settings, decision_id, project_id, rec, actor) -> str:
    from .code_task_service import cancel_run

    runs = [r for r in _runs_started_by(connection, decision_id, rec) if r.startswith("crun")]
    if not runs:
        raise UndoRefused("Nothing this decision started is still running to stop.")
    for run_id in runs:
        cancel_run(connection, run_id, project_id, actor=actor,
                   reason=f"undo of {decision_id} (decided under dev autonomy)")
    return f"stopped {', '.join(runs)}"


def _undo_send_back(connection, settings, decision_id, project_id, rec, actor) -> str:
    words = _undo_cancel(connection, settings, decision_id, project_id, rec, actor)
    return words + "; send it back with a note from the run to have it redone"


def _undo_revert_merge(connection, settings, decision_id, project_id, rec, actor) -> str:
    from .code_task_service import start_followup_task
    from .jobs import JobLeaseService

    parent = rec.get("run_id") or rec.get("code_task_run_id")
    if not parent:
        raise UndoRefused("This merge names no build to revert it from.")
    pr = rec.get("pr_url") or rec.get("pull_request_url") or rec.get("pr_number") or "the merge"
    started = start_followup_task(
        connection, parent_run_id=str(parent), jobs=JobLeaseService(settings),
        instructions=(f"Revert {pr} (merged into {rec.get('pr_base') or 'its base'} under dev "
                      "autonomy; a person asked to undo it). Open the revert as its own change."),
        title=f"Revert {pr}", actor=actor, is_person_request=True, new_change=True)
    return f"started revert build {started.get('run_id') or started.get('id') or ''}".strip()


def _undo_rollback(connection, settings, decision_id, project_id, rec, actor) -> str:
    stack_id = rec.get("stack_deployment_id") or rec.get("deployment_id")
    if rec.get("action") == "deploy_stack" and stack_id:
        from .stack_deploy import rollback_stack_deploy

        done = rollback_stack_deploy(connection.engine, settings, deployment_id=str(stack_id),
                                     actor=actor)
        return f"rolling back: {done.get('id') or done.get('deployment_id') or 'planned'}"
    target = rec.get("target_id")
    run_id = rec.get("deployment_run_id")
    if not target and run_id:
        target = connection.execute(text(
            "SELECT deployment_target_id FROM deployment_runs WHERE id = :i"),
            {"i": run_id}).scalar()
    if not target:
        raise UndoRefused("This deploy names no target to roll back.")
    previous = connection.execute(text(
        "SELECT id, commit_ref FROM deployment_runs WHERE deployment_target_id = :t AND "
        "status = 'succeeded' AND id <> COALESCE(:r, '') ORDER BY finished_at DESC NULLS LAST "
        "LIMIT 1"), {"t": target, "r": run_id}).mappings().first()
    if previous is None or not previous["commit_ref"]:
        raise UndoRefused("There is no earlier successful deployment of this app to return to.")
    from .resource_plane import ResourcePlaneService

    planned = ResourcePlaneService(settings).plan_deployment_run(
        connection, project_id=project_id, deployment_target_id=str(target),
        commit_ref=str(previous["commit_ref"]),
        release_packet={"rollback_of": run_id, "undo_of_decision": decision_id},
        expected_cost_usd_micros=0, reservation_id=None, actor=actor)
    return f"redeploying {str(previous['commit_ref'])[:12]} ({planned.get('id')})"


def _undo_revoke(connection, settings, decision_id, project_id, rec, actor) -> str:
    from .tool_access_requests import revoke_grant

    grants = connection.execute(text(
        "SELECT id FROM mcp_access_grants WHERE decision_id = :d AND project_id = :p "
        "AND status = 'active'"), {"d": decision_id, "p": project_id}).scalars().all()
    if not grants:
        raise UndoRefused("No grant from this decision is still active.")
    for grant_id in grants:
        revoke_grant(connection, project_id, str(grant_id), actor=actor)
    return f"revoked {len(grants)} grant(s)"


def _undo_disable_skill(connection, settings, decision_id, project_id, rec, actor) -> str:
    from . import skill_definitions
    from .skill_registry import disable_skill

    skill_key = str(rec.get("skill_key") or "").strip()
    skill_id = str(rec.get("skill_id") or "").strip()
    if not skill_key and not skill_id:
        raise UndoRefused("This decision names no skill.")
    if skill_key:
        try:
            skill_definitions.set_skill_enabled(
                connection, project_id=project_id, actor=actor, skill_key=skill_key, enabled=False
            )
        except Exception as err:  # noqa: BLE001
            if not skill_id:
                raise UndoRefused(f"Could not disable authored skill {skill_key}: {err}") from err
    target = skill_id or skill_key
    disable_skill(connection, project_id, target, actor=actor)
    return f"disabled {skill_key or skill_id}"


def _undo_remove_self_fix(connection, settings, decision_id, project_id, rec, actor) -> str:
    from .self_fix_install import request_removal

    removal = request_removal(connection, settings, project_id=project_id, actor=actor,
                              sfx_id=rec.get("sfx_id") or rec.get("self_fix_id"))
    return f"removal asked ({removal.get('decision_id') or 'queued'})"


def _undo_remove_instruction(connection, settings, decision_id, project_id, rec, actor) -> str:
    from . import agent_instructions

    role_key = str(rec.get("role_key") or "").strip().lower()
    proposed = rec.get("proposed") if isinstance(rec.get("proposed"), Mapping) else {}
    name = str(proposed.get("name") or rec.get("name") or "").strip()
    ins_id = str(rec.get("instruction_id") or "").strip()
    if not ins_id and role_key and name:
        ins_id = str(connection.execute(text(
            "SELECT id FROM agent_instructions WHERE project_id = :p AND role_key = :r "
            "AND name = :n ORDER BY created_at DESC LIMIT 1"),
            {"p": project_id, "r": role_key, "n": name}).scalar() or "")
    if not role_key or not ins_id:
        raise UndoRefused("No active instruction from this decision could be found to remove.")
    try:
        agent_instructions.remove(connection, project_id, role_key, ins_id, actor=actor)
    except Exception as err:  # noqa: BLE001
        raise UndoRefused(f"Could not remove instruction: {err}") from err
    return f"removed instruction {name or ins_id} from {role_key}"


def _undo_retire_hire(connection, settings, decision_id, project_id, rec, actor) -> str:
    from . import agents

    draft = rec.get("draft") if isinstance(rec.get("draft"), Mapping) else {}
    role_key = str(draft.get("role_key") or rec.get("role_key") or "").strip().lower()
    if not role_key:
        raise UndoRefused("This decision names no hired role to retire.")
    try:
        agents.delete_agent(connection, project_id, role_key, actor=actor)
    except Exception as err:  # noqa: BLE001
        raise UndoRefused(f"Could not retire hired role {role_key}: {err}") from err
    return f"retired hired agent {role_key}"


def _undo_revert_autonomy(connection, settings, decision_id, project_id, rec, actor) -> str:
    from .core import emit_event

    change_id = str(rec.get("autonomy_change_id") or "").strip()
    if not change_id:
        raise UndoRefused("This decision names no autonomy change record.")
    row = connection.execute(text(
        "SELECT id, role_id, role_key, from_level, to_level, status FROM autonomy_changes "
        "WHERE id = :id AND project_id = :p FOR UPDATE"),
        {"id": change_id, "p": project_id}).mappings().first()
    if row is None or row["status"] != "applied":
        raise UndoRefused("This autonomy change is no longer applied.")
    connection.execute(text(
        "UPDATE roles SET autonomy_level = :lvl WHERE id = :r AND project_id = :p"),
        {"lvl": int(row["from_level"]), "r": row["role_id"], "p": project_id})
    connection.execute(text(
        "UPDATE autonomy_changes SET status = 'reverted', updated_at = now() WHERE id = :id"),
        {"id": change_id})
    emit_event(connection, project_id, "role.autonomy_reverted", actor, "role", str(row["role_id"]),
               {"role_key": row["role_key"], "autonomy_change_id": change_id,
                "from_level": int(row["to_level"]), "to_level": int(row["from_level"]),
                "decision_id": decision_id})
    return f"reverted {row['role_key']} autonomy from {row['to_level']} to {row['from_level']}"


def _undo_quarantine_tool(connection, settings, decision_id, project_id, rec, actor) -> str:
    from . import mcp_registry

    server_id = mcp_registry.tool_change_server_id(connection, project_id, dict(rec))
    tool = str(rec.get("tool") or "").strip()
    if not server_id or not tool:
        raise UndoRefused("This decision names no MCP tool or server to re-quarantine.")
    try:
        mcp_registry.refuse_tool_change(connection, project_id, server_id, tool, actor=actor,
                                        decision_id=decision_id)
    except Exception as err:  # noqa: BLE001
        raise UndoRefused(f"Could not quarantine tool {tool}: {err}") from err
    return f"re-quarantined and disabled {tool}"


def _undo_revoke_override(connection, settings, decision_id, project_id, rec, actor) -> str:
    from .core import emit_event

    row = connection.execute(text(
        "UPDATE budget_overrides SET status = 'revoked' "
        "WHERE decision_id = :d AND project_id = :p AND status = 'active' RETURNING id, run_id"),
        {"d": decision_id, "p": project_id}).mappings().first()
    if row is None:
        raise UndoRefused("No active budget override from this decision remains to revoke.")
    emit_event(connection, project_id, "budget.override_revoked", actor, "budget_override",
               str(row["id"]), {"decision_id": decision_id, "run_id": row["run_id"]})
    return f"revoked budget override {row['id']}"


def _undo_rollback_self_improvement(connection, settings, decision_id, project_id, rec, actor) -> str:
    from .core import emit_event
    from .self_improvement import SelfImprovementService

    proposal_id = str(rec.get("proposal_id") or "").strip()
    if not proposal_id:
        raise UndoRefused("This decision names no self-improvement proposal.")
    svc = SelfImprovementService(settings)
    proposal = svc.get_proposal(connection, proposal_id, for_update=True)
    if proposal["project_id"] != project_id:
        raise UndoRefused("Self-improvement proposal belongs to another project.")
    status = str(proposal["status"] or "")
    if status == "rolled_out":
        rolled = svc.rollback(
            connection, proposal_id, actor,
            f"Undo decision {decision_id}",
            None, {"undone": True}, [f"decision:{decision_id}"],
        )
        rolled_id = rolled.get("rollback_artifact_id") if isinstance(rolled, Mapping) else rolled
        return f"rolled back {proposal_id} ({rolled_id or proposal_id})"
    if status in ("canary_approved", "rollout_approved", "rolling_out", "canary_running"):
        connection.execute(text(
            "UPDATE self_improvement_proposals SET status = 'rejected', "
            "status_note = :note, current_decision_id = NULL, updated_at = now() "
            "WHERE id = :id"),
            {"note": f"undone by {actor}"[:300], "id": proposal_id})
        emit_event(connection, project_id, "self_improvement.rejected", actor,
                   "self_improvement_proposal", proposal_id,
                   {"decision_id": decision_id, "undone": True})
        return f"cancelled {status} proposal {proposal_id}"
    raise UndoRefused(f"Proposal {proposal_id} is {status} and cannot be rolled back.")


def _undo_restore_capacity(connection: Any, settings: Any, decision_id: str, project_id: str,
                           rec: dict, actor: str) -> str:
    """The system doctor added a heavy slot (capacity_steward): take it away, by draining."""
    from . import capacity_steward

    return capacity_steward.undo_raise(connection, actor=actor)


UNDO_HANDLERS = {
    "send_back": _undo_send_back,
    "revert_merge": _undo_revert_merge,
    "rollback_deploy": _undo_rollback,
    "revoke_grant": _undo_revoke,
    "disable_skill": _undo_disable_skill,
    "remove_self_fix": _undo_remove_self_fix,
    "remove_instruction": _undo_remove_instruction,
    "retire_hire": _undo_retire_hire,
    "revert_autonomy": _undo_revert_autonomy,
    "quarantine_tool": _undo_quarantine_tool,
    "revoke_override": _undo_revoke_override,
    "rollback_self_improvement": _undo_rollback_self_improvement,
    "cancel_run": _undo_cancel,
    "restore_capacity": _undo_restore_capacity,
}


def undo(connection: Any, settings: Any, decision_id: str, *, project_id: str,
         actor: str) -> dict[str, Any]:
    """Undo one auto-decision by its stored undo kind."""
    from .core import emit_event, now_utc

    rec, auto = _auto(connection, decision_id, project_id)
    if auto.get("undone"):
        raise UndoRefused("Already undone.")
    kind = str(auto.get("undo") or NONE_RECORD)
    if kind.startswith("none:"):
        raise UndoRefused(f"No undo: {kind[5:]}.")
    handler = UNDO_HANDLERS.get(kind)
    if handler is None:
        raise UndoRefused(f"No undo handler for {kind}.")
    words = handler(connection, settings, decision_id, project_id, rec, actor)
    _mark(connection, decision_id, auto, undone=True, undone_by=actor,
          undone_at=now_utc().isoformat(), undo_result=words)
    emit_event(connection, project_id, "decision.auto_decision_undone", actor, "decision",
               decision_id, {"undo_kind": kind, "result": words})
    return {"decision_id": decision_id, "undo": kind, "result": words}


def permits(decision: Mapping[str, Any], actor: Any) -> bool:
    """Whether `actor` is dev autonomy answering a card whose route says act (the person-only
    guards — an architecture, a self-fix install, a paid fix — accept it then, and only then)."""
    if not str(actor or "").startswith(ACTOR_PREFIX):
        return False
    auto = _rec(decision).get("autonomy")
    return isinstance(auto, Mapping) and auto.get("route") == "act"


def describe_rule(action: str) -> dict[str, Any]:
    rule = ACTIONS.get(action) or GATES.get(action)
    return asdict(rule) if rule else {}
