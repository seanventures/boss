"""SEPARATION OF DUTIES (BOSSAPP-1527, threat model R8): the person who asked for a change never
also approves it.

Before this, requester ≠ approver held for one path only (a community merge authorization,
github_merges.authorize). A person could start a deploy, a self-fix, a plan or a spend and then
approve their own card. Now every card that changes PRODUCTION, CODE or MONEY is checked here, in
the one place every approval passes through (decisions.transition), whatever the surface — the
console, the chat agent, MCP `decide`, an approval delegate answering for its person.

THE LIST is `GUARDED` (by card action), `GUARDED_GATES` (a workflow gate, by capability) and
`GUARDED_KINDS` (cards with no action). Every other card BOSS raises is in `NOT_GUARDED` with the
reason it is not a change of production, code or money (a credential only the person can type, a
notice, an answer to a question). `test_separation_of_duties_covers_every_decision_kind` fails
when a card kind is added to autonomy_gate's tables without being placed in one of the two.

WHO ASKED (`requesters`) is read from the card's own ids at approval time, so it holds for every
producer and for cards written before this rule: the card's `requested_by`, the deployment it
gates (created_by), the workflow run it pauses (actor), the build it belongs to (who started it),
the self-fix's build, the meeting a PRD came from. Only PEOPLE count (agent_identity.is_person): an
agent or BOSS itself asking is not a conflict — agents never approve.

TWO EXCEPTIONS, both recorded (`decision.separation_of_duties_waived`, with who, why and the
card's verdict), neither ever available to a setting or an agent:

  * SINGLE-PERSON INSTALL (operator decision on #407: "Solo can self-approve, logged"). An install
    — development OR production tier — whose org has exactly one active person: there is nobody
    else to ask, so that person may approve their own cards, production deploys included. Every
    such approval is recorded and stamped on the card (`recommendation.separation_waived`). The
    moment a second active person exists the rule binds with no exception but break-glass.
  * BREAK-GLASS. An active, unexpired break-glass grant (services/break_glass.py: granted by
    someone with member management, expires, opens a postmortem task) for this person carrying
    `BREAK_GLASS_PERMISSION`.
"""
from __future__ import annotations

import json
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from ..db import release_failed_savepoint

PRODUCTION, CODE, MONEY = "production", "code", "money"

#: The break-glass permission that lets a person approve their own request (audited, expiring).
BREAK_GLASS_PERMISSION = "decision:approve_own_request"
#: The reason recorded when the only active person approves their own request.
SINGLE_PERSON = "single-person install"
#: The event every exception writes.
WAIVED_EVENT = "decision.separation_of_duties_waived"

#: CARDS THAT CHANGE PRODUCTION, CODE OR MONEY, by `recommendation.action`.
GUARDED: dict[str, str] = {
    # code: a merge, a change set, a plan or spec that starts a build, a build started from a card
    "review_pull_request": CODE,
    "approve_change_set": CODE,
    "github.community.merge_authorization": CODE,
    "github.community.dispatch_plan": CODE,
    "resume_code_task": CODE,            # the plan gate of a build
    "review_plan_draft": CODE,
    "review_architecture": CODE,
    "execute_agent_tool": CODE,          # a PRD publish (the plan a build starts from) or a BOSS tool
    "start_recheck_followup": CODE,
    "start_delivery_workflow": CODE,
    "fix_phase_spec_and_retry": CODE,
    "change_sync_branch": CODE,
    "apply_agent_prompt_diff": CODE,
    "activate_authored_skill": CODE,
    "review_tool_change": CODE,
    # production: deploys, infra, environments, BOSS's own install, incidents, authority
    "deploy_host": PRODUCTION,
    "deploy_stack": PRODUCTION,
    "config_deploy": PRODUCTION,
    "review_deployment": PRODUCTION,
    "review_rollback_or_retry": PRODUCTION,
    "approve_changeset": PRODUCTION,
    "reconcile_provider_changeset": PRODUCTION,
    "infra_operation": PRODUCTION,
    "update_deployment_environment_policy": PRODUCTION,
    "plan_governed_changeset": PRODUCTION,
    "review_infra_provisioning": PRODUCTION,
    "promote_agent_deployment": PRODUCTION,
    "incident_squad.mitigate": PRODUCTION,
    "self_fix.install": PRODUCTION,
    "self_improvement.begin_canary": PRODUCTION,
    "self_improvement.rollout": PRODUCTION,
    "storage_delete": PRODUCTION,
    "grant_builder_authority": PRODUCTION,
    "grant_tool_access": PRODUCTION,
    "role.hire": PRODUCTION,
    "role.autonomy_change": PRODUCTION,
    "allow_repository_or_change_clone_target": PRODUCTION,
    "reclassify_or_configure_approved_boundary_adapter": PRODUCTION,
    "rules_forbidden": PRODUCTION,
    # money: spend past a cap, budgets, reservations, settling exposure
    "restore_model_capacity_or_raise_budget": MONEY,
    "model_capacity_exhausted": MONEY,
    "model_capacity_denied": MONEY,
    "increase_budget_or_defer": MONEY,
    "increase_allocation_or_defer": MONEY,
    "raise_cap_or_wait_for_headroom": MONEY,
    "budget_tier2_frozen": MONEY,
    "budget_denied": MONEY,
    "budget.override": MONEY,
    "typed_decision_reconciliation": MONEY,
    "architecture_reconciliation": MONEY,
    "discovery_reconciliation": MONEY,
    "conversation_reconciliation": MONEY,
    "typed_decision_lease_expired": MONEY,
    "reconcile_legacy_model_exposure": MONEY,
    "reconcile_legacy_provider_exposure": MONEY,
    "verify_provider_outcome_before_retry": MONEY,
    "review_model_spend_and_host_effects_before_retry": MONEY,
    "review_model_spend_and_receipts_before_retry": MONEY,
    "create_budget_reservation": MONEY,
    "reserve_budget_before_deployment": MONEY,
    "reserve_provider_budget": MONEY,
    "increase_budget_or_defer_work": MONEY,
    "approve_budget_increase_or_accept_degraded_mode": MONEY,
    "review_provider_spend_kill_switch": MONEY,
    "approve_initiative_budget": MONEY,
    "set_BOSS_INFRA_REAL_PROVISION_ALLOWED": MONEY,
    "configure_or_enable_infra_provisioning": MONEY,
}

#: A workflow gate (a card carrying `capability`, no action), by capability.
GUARDED_GATES: dict[str, str] = {
    "deploy": PRODUCTION, "redeploy": PRODUCTION, "config_deploy": PRODUCTION,
    "promote_config": PRODUCTION, "rollback_config": PRODUCTION,
    "release_approval": PRODUCTION,
    "merge": CODE, "fix_pr": CODE, "spec_review": CODE,
}

#: Cards that carry no action, by `recommendation.kind`.
GUARDED_KINDS: dict[str, str] = {"sre_runbook": PRODUCTION}

#: EVERY OTHER CARD, and why the requester may answer it.
_CREDENTIAL = "a credential or sign-in only the person can enter"
_NOTICE = "a notice; acknowledging it changes nothing"
_ANSWER = "an answer to a question; it changes no production, code or money by itself"
_AGENT = "an agent's own tool call or request; the agent asked, never a person"
_REVIEW = "a review verdict recorded on a run; its effect is gated by a later card"
NOT_GUARDED: dict[str, str] = {
    "retry_when_secret_set": _CREDENTIAL, "configure_target_github_and_retry_phase": _CREDENTIAL,
    "stuck_work_needs_person": _CREDENTIAL, "sign_in_to_subscription_again": _CREDENTIAL,
    "provide_github_token": _CREDENTIAL, "provide_openai_api_key": _CREDENTIAL,
    "review_entitlement_sources": _CREDENTIAL, "store_proposed_secret": _CREDENTIAL,
    "configure_supported_channel": _CREDENTIAL, "configure_or_enable_": _CREDENTIAL,
    "app_secret_live": _CREDENTIAL,
    "waive_finding": _REVIEW, "failure_owner.retry": "a retry re-runs work already approved",
    "review_always_on_build": "a stop the person set for themselves",
    "review_stalled_meeting": _ANSWER, "decide": _ANSWER, "choose_option": _ANSWER,
    "answer_form": _ANSWER, "execution_stage": _ANSWER, "ticket_pickup": _ANSWER,
    "ticket_changed_mid_run": _ANSWER, "resume_workflow": _ANSWER,
    "review_proposed_rules": _ANSWER, "review_proposed_trace": _ANSWER,
    "resume_agent_run": _AGENT, "resume_interrupt": _AGENT, "gateway_tool_call": _AGENT,
    "gateway_ask_person": _AGENT, "gateway_request_approval": _AGENT,
    "apply_wiki_patch": "a wiki page; its history keeps every version",
    "apply_confluence_publish": "a document page; it is edited where it was written",
    "ambient_card": _AGENT, "ambient_route": _AGENT,
    "budget_deferred": _NOTICE, "review_budget_policy": _NOTICE,
    "budget_state_deferred_job": _NOTICE, "review_commitment": _NOTICE,
    "review_cost_anomaly": _NOTICE, "review_deployment_health": _NOTICE,
    "incident_needs_owner": "naming an owner for an incident",
    "coordinate_with_surface_owner": "naming who to coordinate with",
    "restore_metric_evaluator": _ANSWER, "investigate_regression": _ANSWER,
    "use_settled_conclusion_or_reopen_with_new_evidence": _ANSWER,
    "attach_required_evidence": _ANSWER, "resolve_assurance_case": _ANSWER,
    "restore_verifier_preconditions": _ANSWER, "reopen_and_investigate": _ANSWER,
    "design_assumptions": "a record of the readings a build's architect chose; already decided",
    "storage_rule": "a retention rule; deleting under it is its own card",
    "self_fix.remove": "taking a self-fix off puts back the release that was already approved",
    "capacity_raise": "BOSS's own heavy-slot setting, decided by the system doctor",
    "capacity_lower": "BOSS's own heavy-slot setting, decided by the system doctor",
    "capacity_reset": "BOSS's own heavy-slot setting, decided by the system doctor",
    "upsert_comms_channel_policy": "where messages go; no production, code or money",
    "review_plane_sync_failure": _NOTICE, "review_plane_sync_uncertain": _NOTICE,
    "confluence_publish_failed": _NOTICE, "github.community.triage_review": _REVIEW,
    # workflow gates
    "social_publish": "a post; it is a release to the public, asked of a person, not a change",
    "notify": "a message", "github_comment": "a comment",
    "ux_review": _REVIEW, "security_review": _REVIEW, "security_decide": _REVIEW,
    "rules_review": _REVIEW, "regulatory_trace_review": _REVIEW,
    "agent_work": "a step its author set to ask before an agent works it",
    "gate_default": "a gate of a capability that changes nothing outside its run",
    "meeting_item": _ANSWER,
}

RULE_WORDS = {
    PRODUCTION: "Approved by someone other than the person who asked for it (it changes "
                "production)",
    CODE: "Approved by someone other than the person who asked for it (it changes code)",
    MONEY: "Approved by someone other than the person who asked for it (it spends money)",
}


def rule_words(category: str, rec: Mapping[str, Any]) -> str:
    """The rule in words, from what the card TARGETS (video 2 run 8: a staging config deploy said
    "(it changes production)"). A deploy card naming a non-production environment says that
    environment; production, an unknown name or none keeps the category's words."""
    env = str(rec.get("environment") or rec.get("target_environment") or "").strip()
    if category == PRODUCTION and env and _named_non_production(env):
        return ("Approved by someone other than the person who asked for it (it deploys to "
                f"{env})")
    return RULE_WORDS[category]


def _named_non_production(env: str) -> bool:
    """Only a name that SAYS staging or development changes the words: an unknown name reads
    as production, the way every decision about asking a person reads it."""
    from .production import is_named_non_production

    return is_named_non_production(env)


def _rec(decision: Mapping[str, Any]) -> dict[str, Any]:
    rec = decision.get("recommendation")
    if isinstance(rec, str):
        try:
            rec = json.loads(rec)
        except ValueError:
            rec = {}
    return dict(rec) if isinstance(rec, Mapping) else {}


def kind_of(decision: Mapping[str, Any]) -> Optional[tuple[str, str]]:
    """(kind, category) when this card changes production, code or money; else None."""
    rec = _rec(decision)
    action = str(rec.get("action") or "")
    if action:
        return (action, GUARDED[action]) if action in GUARDED else None
    kind = str(rec.get("kind") or "")
    if kind in GUARDED_KINDS:
        return kind, GUARDED_KINDS[kind]
    capability = str(rec.get("capability") or "")
    if capability in GUARDED_GATES:
        return f"gate:{capability}", GUARDED_GATES[capability]
    return None


def card_rule(decision: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """What the card shows: the rule, in words, for a guarded card. No database read."""
    found = kind_of(decision)
    if found is None:
        return None
    out: dict[str, Any] = {"rule": rule_words(found[1], _rec(decision)), "category": found[1],
                           "kind": found[0]}
    waived = _rec(decision).get("separation_waived")
    if isinstance(waived, Mapping) and waived.get("reason"):
        out["waived"] = dict(waived)
        out["waived_words"] = ("Approved by the person who asked for it: the only person on this "
                               "install (logged)" if waived["reason"] == SINGLE_PERSON else
                               "Approved by the person who asked for it under a break-glass grant "
                               "(logged)")
    return out


def progress_words(names: list[str], needed: int) -> str:
    """The two-person rule as the card says it: "Approved by Ana · needs 1 more approver (not the
    requester)", or before anyone approved, "Needs 2 approvers (not the requester)"."""
    left = max(0, int(needed) - len(names))
    if not names:
        return f"Needs {needed} approver{'s' if needed != 1 else ''} (not the requester)"
    who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    if not left:
        return f"Approved by {who}"
    return f"Approved by {who} · needs {left} more approver{'s' if left != 1 else ''} (not the requester)"


def _who_may_approve(connection: Any, org: str, tier: int, read: Any) -> Optional[dict[str, Any]]:
    """`approvals.who_may_approve` in a savepoint of its own: a seat that could not be read loses
    only the "who can approve" line, never the two-person progress beside it."""
    from ..db import rollback_quietly

    point = connection.begin_nested()
    try:
        found = read(connection, org, tier)
        point.commit()
        return found
    except Exception:  # noqa: BLE001 — the line is a courtesy; the refusal still names them
        rollback_quietly(point)
        return None


def with_progress(connection: Any, rule: Optional[dict[str, Any]],
                  decision: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """`rule` (card_rule) with, on a pending card:

    * WHO CAN APPROVE (identity/approvals.who_may_approve), for every tier whose decisions need
      a seat: `approvers_words` ("Who can approve: the CEO or CAO seat (Ana Diaz, Raj Patel), not
      the requester") and `approvers` {seats, holders, vacant, href}. Video 2 practice run: a new
      Admin outside those seats learned it only from the refusal after pressing Approve.
    * the TWO-PERSON RULE's progress on a card of a two-person tier: {needed, approvals: [names],
      progress_words}. Video 2 (2026-12-03): a tier-3 plan card said only "Approved by someone
      other than the person who asked for it", so nobody could tell that one approval was in and
      a second, different person was needed.

    `rule` unchanged when the rule does not apply, it was waived, or nothing can be read."""
    return with_progress_many(connection, [(rule, decision)])[0]


def with_progress_many(connection: Any, items: list[tuple[Optional[dict[str, Any]], Mapping[str, Any]]]
                       ) -> list[Optional[dict[str, Any]]]:
    """`with_progress` for a PAGE of cards: (rule, decision) pairs in, rules out, aligned.

    A FIXED NUMBER OF READS, WHATEVER THE PAGE HOLDS. Each pending guarded card read its org,
    the org's waiver and active people, the requester (five tables), the seat holders and their
    names, and its recorded approvals — about twenty statements a card, so the Approvals inbox
    grew by a statement per row (core-smoke api.statements_per_page, 2026-12-18). The org's
    facts are read once per org, the requesters and recorded approvals once per page, and "who
    may approve" once per (org, tier, requester)."""
    out: list[Optional[dict[str, Any]]] = [rule for rule, _decision in items]
    if connection is None:
        return out
    todo = [i for i, (rule, decision) in enumerate(items)
            if rule is not None and not rule.get("waived")
            and str(decision.get("status") or "pending") in ("pending", "delegated")]
    if not todo:
        return out
    try:
        from ..identity.approvals import TWO_PERSON_TIERS, recorded_many, waiver, who_may_approve_many

        orgs: dict[str, Optional[str]] = {}
        for i in todo:
            project = str(items[i][1].get("project_id") or "")
            if project not in orgs:
                orgs[project] = _org_of(connection, project)
        point = connection.begin_nested()
        try:
            waived = {org: bool(waiver(connection, org)["effective"])
                      for org in dict.fromkeys(o for o in orgs.values() if o)}
            live = [i for i in todo if not waived.get(orgs[str(items[i][1].get("project_id") or "")] or "")]
            with_org = [i for i in live if orgs[str(items[i][1].get("project_id") or "")]]
            try:
                asked_people = requesters_many(connection, [items[i][1] for i in with_org])
            except Exception:  # noqa: BLE001 — a courtesy line; the refusal still applies
                asked_people = [[] for _ in with_org]
            # Every requester's spellings in one read, then "who may approve" for every (tier,
            # requester) of an org in one pass: a fixed number of reads, whatever the page holds.
            card_org = {i: str(orgs[str(items[i][1].get("project_id") or "")]) for i in with_org}
            try:
                spellings = _same_person_keys_many(
                    connection, [(card_org[i], people) for i, people in zip(with_org, asked_people)])
            except Exception:  # noqa: BLE001 — as _requester_keys: nobody read
                spellings = [frozenset() for _ in with_org]
            asks_of: dict[str, dict[tuple, None]] = {}
            key_of: dict[int, tuple] = {}
            for i, asked in zip(with_org, spellings):
                tier = int(items[i][1].get("risk_tier") or 0)
                key_of[i] = (tier, frozenset(asked))
                asks_of.setdefault(card_org[i], {})[key_of[i]] = None
            who_of: dict[tuple, Optional[dict[str, Any]]] = {}
            for org, asks in asks_of.items():
                pairs = list(asks)
                found = _who_may_approve(
                    connection, org, 0, lambda db, o, _t, pairs=pairs, org=org: who_may_approve_many(
                        db, o, pairs, waived=bool(waived.get(org))))
                for pair, who in zip(pairs, found or [None] * len(pairs)):
                    who_of[(org, *pair)] = who
            whos: dict[int, Optional[dict[str, Any]]] = {i: who_of.get((card_org[i], *key_of[i]))
                                                         for i in with_org}
            two = [i for i in live if int(items[i][1].get("risk_tier") or 0) in TWO_PERSON_TIERS]
            recorded_of = recorded_many(connection, [str(items[i][1]["id"]) for i in two]) if two else {}
        except Exception as error:  # noqa: BLE001 — an install without identity tables
            release_failed_savepoint(point, error, connection=connection)
            return out
        point.commit()
    except Exception:  # noqa: BLE001 — the rule's own words still show
        return out
    for i in live:
        rule, decision = items[i]
        approvals = (recorded_of.get(str(decision["id"]), [])
                     if int(decision.get("risk_tier") or 0) in TWO_PERSON_TIERS else None)
        out[i] = _progress(rule, decision, whos.get(i), approvals)
    return out


def _progress(rule: dict[str, Any], decision: Mapping[str, Any], who: Optional[dict[str, Any]],
              approvals: Optional[list[dict[str, Any]]]) -> dict[str, Any]:
    out = dict(rule)
    if who:
        out.update(approvers_words=who["words"],
                   approvers={k: who.get(k) for k in ("seats", "holders", "vacant", "href", "seat_words")})
    if approvals is None:
        return out
    names = [str(a.get("display_name") or "someone") for a in approvals]
    # WHY TWO (video 2 run 8): the card's own facts, never only "tier 3 needs two people".
    why = str(_rec(decision).get("risk_reason") or "").strip()
    return {**out, "needed": 2, "approvals": names, "progress_words": progress_words(names, 2),
            **({"why": why} if why else {})}


# ---- who asked --------------------------------------------------------------------------------

def _rows(connection: Connection, sql: str, params: Mapping[str, Any]) -> list[Any]:
    point = connection.begin_nested()
    try:
        found = [r for r in connection.execute(text(sql), dict(params)).scalars().all() if r]
    except Exception as error:  # noqa: BLE001 — a table an install lacks names nobody
        release_failed_savepoint(point, error, connection=connection)
        return []
    point.commit()
    return found


_BUILD_REQUESTER = ("COALESCE(finalize_ctx->'origin'->>'actor', finalize_ctx->>'requested_by', "
                    "finalize_ctx->>'actor')")


def _pairs(connection: Connection, sql: str, params: Mapping[str, Any]) -> list[tuple]:
    """Rows of a batched read, in a savepoint of their own (a table an install lacks: none)."""
    point = connection.begin_nested()
    try:
        found = [tuple(r) for r in connection.execute(text(sql), dict(params)).all()]
    except Exception as error:  # noqa: BLE001 — a table an install lacks names nobody
        release_failed_savepoint(point, error, connection=connection)
        return []
    point.commit()
    return found


def requesters(connection: Connection, decision: Mapping[str, Any]) -> list[str]:
    """The PEOPLE who asked for what this card approves, from the card's own ids."""
    return requesters_many(connection, [decision])[0]


def requesters_many(connection: Connection, decisions: list[Mapping[str, Any]],
                    *, person: Optional[Any] = None) -> list[list[str]]:
    """`requesters` for a PAGE of cards, in one read per source table — not one per card (the
    Approvals inbox ran these five reads for every pending guarded card: core-smoke's
    api.statements_per_page, 2026-12-18). Aligned with `decisions`. `person(who, project_id)`
    answers "is this a person?" (agent_identity.is_person when not given; a page passes a
    memoised one)."""
    from .agent_identity import is_person

    is_a_person = person or (lambda who, project: is_person(who, connection, project or None))
    cards = []
    for decision in decisions:
        rec = _rec(decision)
        builds = [str(rec[k]) for k in ("run_id", "code_task_run_id", "build_run_id")
                  if isinstance(rec.get(k), str) and rec.get(k)]
        cards.append({
            "rec": rec, "did": str(decision.get("id") or ""),
            "project_id": str(decision.get("project_id") or ""),
            "found": [str(rec[k]) for k in ("requested_by", "requester", "started_by")
                      if isinstance(rec.get(k), str) and rec.get(k)],
            "deployment": str(rec.get("deployment_id") or rec.get("stack_deployment_id") or ""),
            "run": str(rec.get("deployment_run_id") or ""),
            "workflow_run": str(rec.get("workflow_run_id") or ""),
            "builds": builds,
            "self_fix": str(rec.get("self_fix_id") or ""),
            "meeting": str(rec.get("meeting_id") or ""),
        })
    if not cards:
        return []
    dids = sorted({c["did"] for c in cards})

    def by(rows: list[tuple], match) -> None:
        for card in cards:
            card["found"] += [row[-1] for row in rows if row[-1] and match(card, row)]

    rows = _pairs(connection, "SELECT decision_id, id, created_by FROM stack_deployments "
                              "WHERE decision_id = ANY(:d) OR id = ANY(:i)",
                  {"d": dids, "i": sorted({c["deployment"] for c in cards})})
    by(rows, lambda c, r: r[0] == c["did"] or r[1] == c["deployment"])
    rows = _pairs(connection, "SELECT decision_id, id, created_by FROM deployment_runs "
                              "WHERE decision_id = ANY(:d) OR id = ANY(:i)",
                  {"d": dids, "i": sorted({c["run"] for c in cards})})
    by(rows, lambda c, r: r[0] == c["did"] or r[1] == c["run"])
    # The run a card names, and every run with a step that raised it: one row per (run, card).
    rows = _pairs(connection, "SELECT CAST(NULL AS TEXT), id, actor FROM workflow_runs WHERE id = ANY(:w) "
                              "UNION SELECT s.decision_id, r.id, r.actor FROM workflow_step_runs s "
                              "JOIN workflow_runs r ON r.id = s.workflow_run_id "
                              "WHERE s.decision_id = ANY(:d)",
                  {"d": dids, "w": sorted({c["workflow_run"] for c in cards})})
    for card in cards:
        runs = {r[1]: r[2] for r in rows if r[2] and (r[0] == card["did"] or r[1] == card["workflow_run"])}
        card["found"] += list(runs.values())
    fixes = sorted({c["self_fix"] for c in cards if c["self_fix"]})
    if fixes:
        rows = _pairs(connection, "SELECT id, run_id FROM self_fixes WHERE id = ANY(:i)", {"i": fixes})
        for card in cards:
            card["builds"] += [r[1] for r in rows if r[1] and r[0] == card["self_fix"]]
    rows = _pairs(connection, f"SELECT id, decision_id, {_BUILD_REQUESTER} FROM code_task_runs "
                              "WHERE id = ANY(:ids) OR decision_id = ANY(:d)",
                  {"ids": sorted({b for c in cards for b in c["builds"]}), "d": dids})
    by(rows, lambda c, r: r[1] == c["did"] or r[0] in c["builds"])
    meetings = sorted({c["meeting"] for c in cards if c["meeting"]})
    if meetings:
        rows = _pairs(connection, "SELECT id, created_by FROM meetings WHERE id = ANY(:i)",
                      {"i": meetings})
        by(rows, lambda c, r: r[0] == c["meeting"])
    found = [list(dict.fromkeys(str(x).strip() for x in card["found"] if str(x or "").strip()))
             for card in cards]
    if person is None:
        # Every requester on the page in one batch (agent_identity.people_among), not two reads
        # per requester (core-smoke api.statements_per_page, 2026-12-20).
        from .agent_identity import people_among

        known = people_among(connection, [(who, card["project_id"] or None)
                                          for card, whos in zip(cards, found) for who in whos])
        is_a_person = lambda who, project: (who, project or "") in known  # noqa: E731
    return [[who for who in whos if is_a_person(who, card["project_id"])]
            for card, whos in zip(cards, found)]


def _requester_keys(connection: Any, org_id: str, decision: Mapping[str, Any]) -> set[str]:
    """The requester's every spelling, for "who can approve": they are never listed. Empty when
    nobody can be read — the line then lists the seat holders, and the engine still refuses."""
    try:
        return _same_person_keys(connection, org_id, requesters(connection, decision))
    except Exception:  # noqa: BLE001 — a courtesy line; the refusal still applies
        return set()


def _org_of(connection: Connection, project_id: str) -> Optional[str]:
    rows = _rows(connection, "SELECT w.org_id FROM projects p JOIN workspaces w "
                             "ON w.id = p.workspace_id WHERE p.id = :p", {"p": project_id})
    return str(rows[0]) if rows else None


def _same_person_keys(connection: Connection, org_id: Optional[str],
                      ids: Iterable[str]) -> set[str]:
    """Every spelling of these people: the id itself, and the principal a legacy member id was
    taken over by (identity_legacy_mappings), so `ceo` and `usr_…` compare as one person."""
    keys: set[str] = set()
    for raw in ids:
        who = str(raw or "").strip()
        if not who:
            continue
        keys.add(who.lower())
        if org_id and not who.startswith("usr_"):
            keys |= {str(p).lower() for p in _rows(
                connection, "SELECT principal_id FROM identity_legacy_mappings WHERE org_id = :o "
                            "AND legacy_kind = 'member_id' AND legacy_ref = :r", {"o": org_id, "r": who})}
    return keys


def _same_person_keys_many(connection: Connection, asks: list[tuple[Optional[str], Iterable[str]]]
                           ) -> list[frozenset]:
    """`_same_person_keys` for a page of (org, requester ids), aligned, in one read of the legacy
    mappings for the whole page — not one per requester."""
    wanted: dict[str, set[str]] = {}
    for org_id, ids in asks:
        for raw in ids:
            who = str(raw or "").strip()
            if org_id and who and not who.startswith("usr_"):
                wanted.setdefault(str(org_id), set()).add(who)
    taken: dict[tuple[str, str], set[str]] = {}
    if wanted:
        orgs = sorted(wanted)
        refs = sorted({r for refs in wanted.values() for r in refs})
        for org_id, ref, principal in _pairs(
                connection, "SELECT org_id, legacy_ref, principal_id FROM identity_legacy_mappings "
                            "WHERE org_id = ANY(:o) AND legacy_kind = 'member_id' AND legacy_ref = ANY(:r)",
                {"o": orgs, "r": refs}):
            if principal:
                taken.setdefault((str(org_id), str(ref)), set()).add(str(principal).lower())
    out: list[frozenset] = []
    for org_id, ids in asks:
        keys: set[str] = set()
        for raw in ids:
            who = str(raw or "").strip()
            if not who:
                continue
            keys.add(who.lower())
            if org_id and not who.startswith("usr_"):
                keys |= taken.get((str(org_id), who), set())
        out.append(frozenset(keys))
    return out


# ---- the exceptions ---------------------------------------------------------------------------

def active_people(connection: Connection, project_id: str, *, identity: bool = False) -> int:
    """How many people can approve in this project's ORG — never one project's members, or a
    person in a team org could self-approve from a project where they are alone (or after
    removing a co-member). The larger of: the org's active identity people
    (identity/approvals._active_people, the two-person waiver's count) and the distinct active
    human members, not role agents, across every project of the org. `identity` is kept for the
    caller; the count is the same whichever rules decide the approval."""
    del identity
    org = _org_of(connection, project_id)
    people = 0
    if org:
        point = connection.begin_nested()
        try:
            from ..identity import approvals

            people = len(approvals._active_people(connection, org))
        except Exception as error:  # noqa: BLE001 — no identity tables: the members count
            release_failed_savepoint(point, error, connection=connection)
        else:
            point.commit()
    members = _rows(connection,
                    "SELECT DISTINCT m.member_id FROM project_members m "
                    "JOIN projects p ON p.id = m.project_id "
                    "JOIN workspaces w ON w.id = p.workspace_id "
                    "WHERE (w.org_id = :o OR (CAST(:o AS TEXT) IS NULL AND m.project_id = :p)) "
                    "AND m.member_type = 'human' AND COALESCE(m.status, 'active') = 'active' "
                    "AND NOT EXISTS (SELECT 1 FROM roles r WHERE r.project_id = m.project_id "
                    "AND r.role_key = m.member_id)", {"o": org, "p": project_id})
    return max(people, len(members))


def _card_is_production(connection: Connection, decision: Mapping[str, Any]) -> tuple[bool, str]:
    """Whether the card itself acts on production, by the ONE resolver (services/production.py)
    on the card's own scope (autonomy_gate's rule for it), with the words why."""
    from . import autonomy_gate, production

    rule = autonomy_gate.rule_for(decision)
    if rule is None or rule.cls == autonomy_gate.ASK_PROD_RELEASE:
        return True, "a release to production by construction"
    rec = _rec(decision)
    if rule.scope:
        scope = autonomy_gate._scope_of(rec, rule)
        if rule.scope == "incident":
            scope = {"environment": rec.get("environment") or rec.get("incident_environment")}
        verdict = production.resolve(connection, scope,
                                     project_id=str(decision.get("project_id") or "") or None)
        return verdict.prod, verdict.words
    return False, "not production"


def _break_glass(connection: Connection, project_id: str, people: Iterable[str]) -> Optional[str]:
    """An active, unexpired break-glass grant for one of these ids carrying the permission."""
    from .break_glass import active_grant

    for who in dict.fromkeys(p for p in people if p):
        point = connection.begin_nested()
        try:
            grant = active_grant(connection, project_id, who, BREAK_GLASS_PERMISSION)
        except Exception as error:  # noqa: BLE001 — no grant table: no break-glass
            release_failed_savepoint(point, error, connection=connection)
            continue
        point.commit()
        if grant:
            return str(grant["id"])
    return None


def _name(connection: Connection, project_id: str, who: str) -> str:
    """The requester by name: a principal's (people_names), else the project member's."""
    from .people_names import principal_name

    try:
        named = principal_name(who, connection)
    except Exception:  # noqa: BLE001 — a name is a nicety
        named = None
    if named and named != who:
        return named
    rows = _rows(connection, "SELECT display_name FROM project_members WHERE project_id = :p "
                             "AND member_id = :m AND display_name <> ''", {"p": project_id, "m": who})
    return str(rows[0]) if rows else who


def refusal(connection: Connection, decision: Mapping[str, Any], approver_ids: Iterable[str],
            *, actor: str, identity: bool = False) -> Optional[str]:
    """WHY these approvers may not approve this card (the requester approving their own change),
    or None. An exception that lets it through is recorded here, in the approval's transaction."""
    found = kind_of(decision)
    if found is None:
        return None
    kind, category = found
    project_id = str(decision.get("project_id") or "")
    asked = requesters(connection, decision)
    if not asked:
        return None
    org = _org_of(connection, project_id)
    approvers = [a for a in dict.fromkeys(str(x or "").strip() for x in approver_ids) if a]
    mine = _same_person_keys(connection, org, approvers)
    clash = [p for p in asked if _same_person_keys(connection, org, [p]) & mine]
    if not clash:
        return None
    from . import production

    details = {"kind": kind, "category": category, "requester": clash[0], "approver": actor}
    grant = _break_glass(connection, project_id, approvers)
    if grant:
        _waive(connection, decision, actor, {**details, "reason": "break_glass",
                                             "break_glass_grant_id": grant})
        return None
    people = active_people(connection, project_id, identity=identity)
    if people <= 1:
        install = production.resolve_install()
        prod_card, card_words = _card_is_production(connection, decision) \
            if category == PRODUCTION else (False, "not production")
        _waive(connection, decision, actor,
               {**details, "reason": SINGLE_PERSON, "active_people": people,
                "install": install.words, "card": card_words, "production_card": prod_card})
        return None
    name = _name(connection, project_id, clash[0])
    what = {PRODUCTION: "a production change", CODE: "a code change", MONEY: "spend"}[category]
    # THE REFUSAL SAYS WHAT THE CARD SAYS (onboarding-chain journey, 2026-12-03): a staging card's
    # rule reads "(it deploys to staging)", so its refusal never calls it a production change.
    env = str(_rec(decision).get("environment") or _rec(decision).get("target_environment")
              or "").strip()
    if category == PRODUCTION and env and _named_non_production(env):
        what = f"a change that deploys to {env}"
    return (f"Separation of duties: {name} asked for this, so someone else approves it — the "
            f"person who requests {what} never also approves it. Ask another of the {people} "
            f"people who may approve here. (An emergency uses a break-glass grant with the "
            f"{BREAK_GLASS_PERMISSION} permission, which expires and is audited.)")


def _waive(connection: Connection, decision: Mapping[str, Any], actor: str,
           details: dict[str, Any]) -> None:
    """Record an exception: the event, and a stamp on the card so it shows who approved their own
    request and why (kept by the approval's own UPDATE, which merges into recommendation)."""
    from .core import emit_event, now_utc

    decision_id = str(decision["id"])
    emit_event(connection, str(decision.get("project_id") or ""), WAIVED_EVENT, actor,
               "decision", decision_id, details)
    stamp = {"reason": details["reason"], "by": actor, "requester": details.get("requester"),
             "at": now_utc().isoformat(),
             **({"break_glass_grant_id": details["break_glass_grant_id"]}
                if details.get("break_glass_grant_id") else {})}
    connection.execute(text(
        "UPDATE decisions SET recommendation = COALESCE(recommendation, '{}'::jsonb) "
        "|| jsonb_build_object('separation_waived', CAST(:s AS JSONB)) WHERE id = :d"),
        {"s": json.dumps(stamp), "d": decision_id})
