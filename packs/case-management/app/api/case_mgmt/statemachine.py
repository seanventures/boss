"""The alert and case state machines (SPEC §4), enforced server-side.

Each machine is a table of `Transition`s: the states it leaves, the action, who may make it,
what the payload must carry, the guards, and how it changes the record. `check()` answers the
one question the API asks before any write, in a fixed order, so every refusal is explainable:

  1. an AGENT identity is refused every transition (403, `agent_cannot_decide`). The SPEC bars
     agents from the ★ transitions; this pack goes further and bars them from every state
     change, because no agent needs one (the assistant drafts, links and recommends; a person
     decides). The ★ flag is still recorded per transition for the audit and the UI.
  2. an action the current state does not offer: 409 with the actions that ARE allowed.
  3. an actor without a role that may make it: 403 (`role_not_permitted`).
  4. a missing payload field or a failed guard: 409 with the guard's reason. Four-eyes
     failures are guards: "You are the maker" is a 409, as AT-10 asks.

Guards are extensible: another stream (screening, narratives, decisions) adds one with
`machine.add_guard(action, fn)`; `fn(record, ctx)` returns a refusal reason or None. The
approval routing is a replaceable `ApprovalPolicy` (the default reads the limits matrix).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Callable, Iterable, Mapping, Optional, Protocol

from .config import BANDS, MLRO_QUEUE_ID, PackConfig
from .model import Alert, Case, Record


# ---- identities -------------------------------------------------------------------------------

@dataclass(frozen=True)
class Actor:
    """Who is acting. `kind` is user | agent | system | service. An agent identity (the AI
    investigator assistant's service identity) is never allowed a transition."""
    id: str
    roles: frozenset = frozenset()
    kind: str = "user"
    groups: frozenset = frozenset()
    display_name: str = ""

    @property
    def is_agent(self) -> bool:
        return self.kind == "agent"

    @property
    def is_system(self) -> bool:
        return self.kind == "system"

    def has(self, *roles: str) -> bool:
        return bool(self.roles & set(roles))


SYSTEM = Actor(id="system", kind="system", roles=frozenset({"system"}))


class TransitionRefused(Exception):
    """A refused move. `status` is the HTTP answer (409 invalid move / guard, 403 not
    permitted, 404 no such record); `allowed` lists the actions this actor could take."""

    def __init__(self, reason: str, *, status: int = 409, code: str = "invalid_transition",
                 allowed: Iterable[str] = (), action: str = "", state: str = ""):
        super().__init__(reason)
        self.reason, self.status, self.code = reason, status, code
        self.allowed, self.action, self.state = sorted(set(allowed)), action, state

    def to_dict(self) -> dict[str, Any]:
        return {"error": self.code, "reason": self.reason, "allowed": self.allowed,
                "action": self.action, "state": self.state}


# ---- approval routing -------------------------------------------------------------------------

#: The approver ladder: a lower tier may "approve and route" to a higher one.
TIER_RANK = {"checker": 1, "mlro": 2}


class ApprovalPolicy(Protocol):
    def required_chain(self, kind: str, band: str, exposure: Decimal,
                       outcome: Optional[str]) -> list[str]: ...

    def personal_limit(self, actor: Actor) -> Optional[Decimal]: ...


@dataclass
class MatrixApprovalPolicy:
    """The default policy: SPEC §5.3's matrix from `limits.matrix`, personal limits from
    `limits.users_max_exposure` (by user id or group; the tightest wins)."""
    config: PackConfig

    def required_chain(self, kind: str, band: str, exposure: Decimal,
                       outcome: Optional[str] = None) -> list[str]:
        matrix = self.config.get("limits", "matrix")
        if kind == "case_outcome":
            if outcome in ("sar_filed", "str_filed"):
                kind = "sar_recommendation"
            elif outcome == "risk_rating_changed":
                kind = "risk_rating_change"
            elif outcome == "exit_relationship":
                kind = "exit_relationship"
            else:
                kind = "case_close"
        rows = matrix.get(kind)
        if rows is None:
            return ["mlro"]          # an unknown kind is never unapproved
        if isinstance(rows, list):
            row = next((r for r in rows if r.get("max_exposure") is None
                        or Decimal(str(exposure)) <= Decimal(str(r["max_exposure"]))), rows[-1])
        else:
            row = rows
        return list(row.get(band, ["mlro"]))

    def personal_limit(self, actor: Actor) -> Optional[Decimal]:
        limits = self.config.get("limits", "users_max_exposure") or {}
        found = [Decimal(str(limits[k]["max_exposure"] if isinstance(limits[k], dict)
                             else limits[k]))
                 for k in [actor.id, *sorted(actor.groups)] if k in limits]
        return min(found) if found else None


# ---- the machine ------------------------------------------------------------------------------

@dataclass
class Context:
    actor: Actor
    now: datetime
    config: PackConfig
    payload: Mapping[str, Any] = field(default_factory=dict)
    policy: Optional[ApprovalPolicy] = None
    #: queue record for the alert (owner and members), resolved by the service
    queue: Optional[Mapping[str, Any]] = None
    #: roles of another user the action names (assign: the assignee)
    roles_of: Callable[[str], frozenset] = lambda _uid: frozenset()
    #: filled by apply(): what happened beyond the state change, for the audit log
    effects: dict[str, Any] = field(default_factory=dict)


Guard = Callable[[Record, Context], Optional[str]]
Apply = Callable[[Record, Context], str]     # returns the new state


@dataclass(frozen=True)
class Transition:
    action: str
    sources: tuple
    target: str                     # a state, or "*" when apply() decides (approve, legal hold)
    roles: frozenset                # who may make it; "system" = the system only
    star: bool = False              # ★: a human decision (never an agent)
    needs: tuple = ()               # payload keys that must be present and non-empty
    guards: tuple = ()
    apply: Optional[Apply] = None
    event: str = ""                 # the audit event name


class StateMachine:
    def __init__(self, name: str, transitions: Iterable[Transition]):
        self.name = name
        self.transitions = list(transitions)
        self._extra: dict[str, list[Guard]] = {}

    def add_guard(self, action: str, guard: Guard) -> None:
        if not any(t.action == action for t in self.transitions):
            raise KeyError(f"{self.name} has no action {action!r}")
        self._extra.setdefault(action, []).append(guard)

    def actions_from(self, state: str) -> list[Transition]:
        return [t for t in self.transitions if state in t.sources or "*" in t.sources]

    def allowed(self, record: Record, ctx: Context) -> list[str]:
        """The actions this actor could attempt from the record's state (role check only)."""
        if ctx.actor.is_agent:
            return []
        return sorted({t.action for t in self.actions_from(record.state)
                       if _role_ok(t, record, ctx)})

    def resolve(self, record: Record, action: str, ctx: Context) -> Transition:
        """The transition to make, or TransitionRefused in the documented order."""
        state = record.state
        if ctx.actor.is_agent:
            star = any(t.star for t in self.transitions if t.action == action)
            raise TransitionRefused(
                f"agent identity {ctx.actor.id} cannot make the {action} transition"
                + (" (a human decision)" if star else "")
                + ": the AI drafts, links and recommends; a person decides",
                status=403, code="agent_cannot_decide", action=action, state=state)
        offered = [t for t in self.actions_from(state) if t.action == action]
        if not offered:
            raise TransitionRefused(
                f"{action} is not allowed from {state}", status=409,
                code="invalid_transition", allowed=self.allowed(record, ctx),
                action=action, state=state)
        permitted = [t for t in offered if _role_ok(t, record, ctx)]
        if not permitted:
            need = sorted({r for t in offered for r in t.roles})
            raise TransitionRefused(
                f"{action} needs one of the roles {', '.join(need)}", status=403,
                code="role_not_permitted", allowed=self.allowed(record, ctx),
                action=action, state=state)
        reasons: list[str] = []
        for t in permitted:
            missing = [k for k in t.needs if _blank(ctx.payload.get(k))]
            if missing:
                reasons.append(f"{action} needs {', '.join(missing)}")
                continue
            failed = next((r for r in (g(record, ctx) for g in
                                       (*t.guards, *self._extra.get(action, ()))) if r), None)
            if failed:
                reasons.append(failed)
                continue
            return t
        raise TransitionRefused(reasons[0], status=409, code="guard_failed",
                                allowed=self.allowed(record, ctx), action=action, state=state)

    def fire(self, record: Record, action: str, ctx: Context) -> tuple[str, str, Transition]:
        """Check and apply: mutates the record; returns (from_state, to_state, transition)."""
        t = self.resolve(record, action, ctx)
        before = record.state
        after = t.apply(record, ctx) if t.apply else t.target
        record.state = after
        return before, after, t


def _blank(v: Any) -> bool:
    return v is None or (isinstance(v, str) and not v.strip()) or v == [] or v == {}


def _role_ok(t: Transition, record: Record, ctx: Context) -> bool:
    actor = ctx.actor
    if "system" in t.roles:
        return actor.is_system
    if actor.is_system or actor.is_agent:
        return False
    if actor.roles & t.roles:
        return True
    # "supervisor": the queue's owner (a user id or a role) may assign/release
    if "supervisor" in t.roles and ctx.queue is not None:
        owner = ctx.queue.get("owner")
        if owner == actor.id or owner in actor.roles or owner in actor.groups:
            return True
    if "assignee" in t.roles and isinstance(record, Alert):
        return record.assignee_id is not None and record.assignee_id == actor.id
    return False


# ---- alert machine (SPEC §4.1) ----------------------------------------------------------------

ALERT_OPEN_STATES = ("new", "queued", "in_triage", "pending_fp_approval")
ALERT_CLOSED_STATES = ("closed_fp", "promoted")


def _is_assignee(alert: Alert, ctx: Context) -> Optional[str]:
    if alert.assignee_id != ctx.actor.id:
        return f"only the assignee ({alert.assignee_id or 'nobody'}) can do this; claim it first"
    return None


def _in_queue(uid_roles: frozenset, ctx: Context) -> bool:
    members = set((ctx.queue or {}).get("members") or [])
    return not members or bool(uid_roles & members)


def _claim_guard(alert: Alert, ctx: Context) -> Optional[str]:
    if not _in_queue(ctx.actor.roles, ctx):
        return "you hold no role in this queue"
    return None


def _assign_guard(alert: Alert, ctx: Context) -> Optional[str]:
    if not _in_queue(ctx.roles_of(str(ctx.payload["assignee_id"])), ctx):
        return "the assignee holds no role in this queue"
    return None


def _reason_code_guard(scope: str) -> Guard:
    def guard(rec: Record, ctx: Context) -> Optional[str]:
        code = ctx.payload.get("reason_code")
        if code not in ctx.config.reason_codes(scope):
            return f"reason code {code!r} is not one of the configured {scope} reason codes"
        return None
    return guard


def _not_admin(rec: Record, ctx: Context) -> Optional[str]:
    if ctx.actor.has("admin"):
        return "an admin cannot approve anything (segregation of duties)"
    return None


def _fp_chain(alert: Alert, ctx: Context) -> list[str]:
    if not ctx.config.fp_close_requires_checker(alert.risk_band):
        return []
    policy = ctx.policy or MatrixApprovalPolicy(ctx.config)
    chain = policy.required_chain("alert_fp_close", alert.risk_band, alert.amount_total, None)
    return chain or ["checker"]


def _fp_needs_checker(alert: Alert, ctx: Context) -> Optional[str]:
    return None if _fp_chain(alert, ctx) else "no checker is required for this band"


def _fp_no_checker(alert: Alert, ctx: Context) -> Optional[str]:
    return "a checker is required for this band" if _fp_chain(alert, ctx) else None


def _fp_approver(alert: Alert, ctx: Context) -> Optional[str]:
    if alert.fp_maker_id == ctx.actor.id:
        return "You are the maker: a maker can never approve their own decision"
    chain = _fp_chain(alert, ctx) or ["checker"]
    need = max(TIER_RANK.get(r, 2) for r in chain)
    have = max((TIER_RANK.get(r, 0) for r in ctx.actor.roles), default=0)
    if have < need:
        return f"this band's FP close needs {chain[-1]} approval"
    return None


def _apply_claim(alert: Alert, ctx: Context) -> str:
    alert.assignee_id = ctx.actor.id
    return "in_triage"


def _apply_assign(alert: Alert, ctx: Context) -> str:
    ctx.effects["previous_assignee"] = alert.assignee_id
    alert.assignee_id = str(ctx.payload["assignee_id"])
    return "in_triage"


def _apply_release(alert: Alert, ctx: Context) -> str:
    alert.assignee_id = None
    return "queued"


def _apply_fp_propose(alert: Alert, ctx: Context) -> str:
    alert.close_reason_code = ctx.payload["reason_code"]
    alert.fp_maker_id = ctx.actor.id
    if ctx.config.get("rules", "sla_pause_on_approval"):
        alert.sla_paused_at = ctx.now
    return "pending_fp_approval"


def _resume_sla(alert: Alert, ctx: Context) -> None:
    if alert.sla_paused_at and alert.sla_due_at:
        alert.sla_due_at = alert.sla_due_at + (ctx.now - alert.sla_paused_at)
    alert.sla_paused_at = None


def _apply_fp_close(alert: Alert, ctx: Context) -> str:
    alert.close_reason_code = ctx.payload["reason_code"]
    alert.fp_maker_id = ctx.actor.id
    alert.closed_at = ctx.now
    return "closed_fp"


def _apply_fp_approve(alert: Alert, ctx: Context) -> str:
    _resume_sla(alert, ctx)
    alert.closed_at = ctx.now
    ctx.effects["maker"] = alert.fp_maker_id
    return "closed_fp"


def _apply_fp_return(alert: Alert, ctx: Context) -> str:
    _resume_sla(alert, ctx)
    alert.close_reason_code = None
    alert.fp_maker_id = None
    return "in_triage"


def _apply_promote(alert: Alert, ctx: Context) -> str:
    alert.case_id = str(ctx.payload["case_id"])
    alert.closed_at = ctx.now
    return "promoted"


def _apply_reopen_alert(alert: Alert, ctx: Context) -> str:
    alert.closed_at = None
    alert.close_reason_code = None
    alert.fp_maker_id = None
    alert.assignee_id = None
    return "in_triage"


WORKERS = frozenset({"analyst", "investigator"})
APPROVERS = frozenset({"checker", "mlro"})

ALERT_MACHINE = StateMachine("alert", [
    Transition("route", ("new",), "queued", frozenset({"system"}), event="alert.routed"),
    Transition("claim", ("queued",), "in_triage", frozenset({"analyst", "investigator"}),
               guards=(_claim_guard,), apply=_apply_claim, event="alert.claimed"),
    Transition("assign", ("queued", "in_triage"), "in_triage",
               frozenset({"supervisor", "mlro"}), needs=("assignee_id",),
               guards=(_assign_guard,), apply=_apply_assign, event="alert.assigned"),
    Transition("release", ("in_triage",), "queued", frozenset({"assignee", "supervisor"}),
               apply=_apply_release, event="alert.released"),
    Transition("close_fp", ("in_triage",), "pending_fp_approval", WORKERS,
               needs=("reason_code", "note"),
               guards=(_is_assignee, _reason_code_guard("alert"), _fp_needs_checker),
               apply=_apply_fp_propose, event="alert.fp_proposed"),
    Transition("close_fp", ("in_triage",), "closed_fp", WORKERS, star=True,
               needs=("reason_code", "note"),
               guards=(_is_assignee, _reason_code_guard("alert"), _fp_no_checker),
               apply=_apply_fp_close, event="alert.closed"),
    Transition("approve", ("pending_fp_approval",), "closed_fp", APPROVERS, star=True,
               guards=(_not_admin, _fp_approver), apply=_apply_fp_approve,
               event="alert.fp_approved"),
    Transition("return", ("pending_fp_approval",), "in_triage", APPROVERS, needs=("comment",),
               guards=(_not_admin,), apply=_apply_fp_return, event="alert.fp_returned"),
    Transition("promote", ("in_triage",), "promoted", WORKERS, needs=("case_id",),
               guards=(_is_assignee,), apply=_apply_promote, event="alert.promoted"),
    Transition("link_case", ("in_triage",), "promoted", WORKERS, needs=("case_id",),
               guards=(_is_assignee,), apply=_apply_promote, event="alert.promoted"),
    Transition("reopen", ("closed_fp",), "in_triage", frozenset({"mlro"}), star=True,
               needs=("reason",), apply=_apply_reopen_alert, event="alert.reopened"),
])


# ---- case machine (SPEC §4.2) -----------------------------------------------------------------

CASE_OPEN_STATES = ("open", "investigating", "escalated", "pending_approval", "approved",
                    "sar_drafting", "sar_ready", "sar_filed")
SAR_OUTCOMES = ("sar_filed", "str_filed")
#: A true sanctions match allows only these outcomes (SPEC §6.1.4); the screening stream's
#: guard uses it.
SANCTIONS_ALLOWED_OUTCOMES = ("sar_filed", "str_filed", "exit_relationship")


def _owner_or_unowned(case: Case, ctx: Context) -> Optional[str]:
    if case.owner_id and case.owner_id != ctx.actor.id and not ctx.actor.has("mlro"):
        return f"this case is owned by {case.owner_id}"
    return None


def _start_guard(case: Case, ctx: Context) -> Optional[str]:
    if case.state == "escalated" and not ctx.actor.has("mlro") \
            and case.owner_id != ctx.actor.id:
        return "an escalated case restarts with the MLRO or an investigator the MLRO assigns"
    if case.state == "open" and not ctx.actor.has("investigator"):
        return "an investigator starts the case"
    return _owner_or_unowned(case, ctx)


def _is_owner(case: Case, ctx: Context) -> Optional[str]:
    if case.owner_id != ctx.actor.id:
        return f"only the case owner ({case.owner_id or 'nobody'}) can do this"
    return None


def _outcome_guard(case: Case, ctx: Context) -> Optional[str]:
    outcome = ctx.payload.get("outcome")
    if outcome not in ctx.config.get("fields", "case_outcomes"):
        return f"outcome {outcome!r} is not a configured case outcome"
    return None


def _case_approver(case: Case, ctx: Context) -> Optional[str]:
    uid = ctx.actor.id
    if uid == case.maker_id:
        return "You are the maker: a maker can never approve their own decision"
    if uid in case.narrative_editor_ids:
        return "You are the maker: a narrative editor counts as a maker"
    if uid in case.approver_ids:
        return "you already approved a tier of this decision: one person never approves two"
    return None


def _apply_start(case: Case, ctx: Context) -> str:
    if case.owner_id is None:
        case.owner_id = ctx.actor.id
    if case.state == "escalated" and ctx.payload.get("owner_id"):
        case.owner_id = str(ctx.payload["owner_id"])
    return "investigating"


def _apply_escalate(case: Case, ctx: Context) -> str:
    case.queue_id = MLRO_QUEUE_ID
    if case.detected_at is None:
        case.detected_at = ctx.now
    return "escalated"


def _apply_propose(case: Case, ctx: Context) -> str:
    case.proposed_outcome = str(ctx.payload["outcome"])
    case.reason_code = str(ctx.payload["reason_code"])
    case.maker_id = ctx.actor.id
    case.approver_ids = []
    case.tiers_satisfied = []
    case.approval_chain = _chain_for(case, ctx)
    if case.proposed_outcome in SAR_OUTCOMES and case.detected_at is None:
        case.detected_at = ctx.now
    return "pending_approval"


def _chain_for(case: Case, ctx: Context) -> list[str]:
    policy = ctx.policy or MatrixApprovalPolicy(ctx.config)
    return policy.required_chain("case_outcome", case.risk_band, case.exposure_amount,
                                 case.proposed_outcome) or ["checker"]


def _rank(actor: Actor) -> int:
    return max((TIER_RANK.get(r, 0) for r in actor.roles), default=0)


def _within_limit(case: Case, ctx: Context) -> bool:
    policy = ctx.policy or MatrixApprovalPolicy(ctx.config)
    limit = policy.personal_limit(ctx.actor)
    return limit is None or Decimal(str(case.exposure_amount)) <= limit


def _top_tier_limit(case: Case, ctx: Context) -> Optional[str]:
    chain = case.approval_chain or _chain_for(case, ctx)
    due = chain[min(len(case.tiers_satisfied), len(chain) - 1)]
    if due == "mlro" and _rank(ctx.actor) >= TIER_RANK["mlro"] \
            and not _within_limit(case, ctx):
        return "the exposure is above your approval limit and there is no higher tier"
    return None


def _apply_approve(case: Case, ctx: Context) -> str:
    """One approval. An approver at or above the due tier, within their personal limit,
    satisfies it. Anyone else on the ladder "approves and routes": the approval is recorded
    (they reviewed it; they can never approve another tier) and the decision goes on to the
    next tier (decision.routed_next_tier)."""
    if not case.approval_chain:
        case.approval_chain = _chain_for(case, ctx)
    chain = list(case.approval_chain)
    done = list(case.tiers_satisfied)
    due = chain[len(done)]
    case.approver_ids = [*case.approver_ids, ctx.actor.id]
    if _rank(ctx.actor) >= TIER_RANK.get(due, 2):
        if _within_limit(case, ctx):
            done.append(due)
            ctx.effects["tier"] = due
        else:                                  # over a personal limit: the next tier decides
            chain[len(done)] = _next_tier(due)
            ctx.effects["tier"] = "review"
    else:
        ctx.effects["tier"] = "review"
    case.approval_chain, case.tiers_satisfied = chain, done
    if len(done) >= len(chain):
        case.outcome = case.proposed_outcome
        ctx.effects["final"] = True
        return "approved"
    ctx.effects["routed_to"] = chain[len(done)]
    return "pending_approval"


def _next_tier(tier: str) -> str:
    return "mlro" if tier == "checker" else tier


def _clear_proposal(case: Case, *, clear_outcome: bool) -> None:
    case.maker_id = None
    case.approver_ids = []
    case.approval_chain = []
    case.tiers_satisfied = []
    if clear_outcome:
        case.proposed_outcome = None
        case.reason_code = None


def _apply_return(case: Case, ctx: Context) -> str:
    _clear_proposal(case, clear_outcome=False)
    return "investigating"


def _apply_reject(case: Case, ctx: Context) -> str:
    _clear_proposal(case, clear_outcome=True)
    return "investigating"


def _apply_after_approval(case: Case, ctx: Context) -> str:
    return "sar_drafting" if case.outcome in SAR_OUTCOMES else "closed"


def _apply_close(case: Case, ctx: Context) -> str:
    case.closed_at = ctx.now
    return "closed"


def _apply_filing(case: Case, ctx: Context) -> str:
    # The SarReport record (external_ref, filed_at) belongs to the decisions stream; the
    # values ride in the audit event's `after` until it lands.
    ctx.effects["external_ref"] = str(ctx.payload["external_ref"])
    ctx.effects["filed_at"] = str(ctx.payload["filed_at"])
    return "sar_filed"


def _apply_withdraw(case: Case, ctx: Context) -> str:
    case.outcome = "no_action"
    case.closed_at = ctx.now
    return "closed"


def _apply_reopen_case(case: Case, ctx: Context) -> str:
    case.closed_at = None
    case.reopen_count += 1
    _clear_proposal(case, clear_outcome=True)
    case.outcome = None
    return "investigating"


def _apply_legal_hold(case: Case, ctx: Context) -> str:
    case.legal_hold = bool(ctx.payload.get("on"))
    return case.state


def _closed_after_approval(case: Case, ctx: Context) -> Optional[str]:
    return None if case.outcome and case.outcome not in SAR_OUTCOMES else \
        "an approved SAR outcome goes to sar_drafting"


def _sar_after_approval(case: Case, ctx: Context) -> Optional[str]:
    return None if case.outcome in SAR_OUTCOMES else "only a SAR outcome drafts a SAR"


ALL_CASE_STATES = (*CASE_OPEN_STATES, "closed")

CASE_MACHINE = StateMachine("case", [
    Transition("start", ("open", "escalated"), "investigating",
               frozenset({"investigator", "mlro"}), guards=(_start_guard,),
               apply=_apply_start, event="case.state_changed"),
    Transition("escalate", ("investigating",), "escalated", frozenset({"investigator"}),
               needs=("reason",), guards=(_is_owner,), apply=_apply_escalate,
               event="case.escalated"),
    Transition("propose", ("investigating",), "pending_approval", frozenset({"investigator"}),
               star=True, needs=("outcome", "reason_code"),
               guards=(_is_owner, _outcome_guard, _reason_code_guard("case")),
               apply=_apply_propose, event="decision.proposed"),
    Transition("approve", ("pending_approval",), "*", APPROVERS, star=True,
               guards=(_not_admin, _case_approver, _top_tier_limit), apply=_apply_approve,
               event="decision.approved"),
    Transition("return", ("pending_approval",), "investigating", APPROVERS,
               needs=("comment",), guards=(_not_admin,), apply=_apply_return,
               event="decision.returned"),
    Transition("reject", ("pending_approval",), "investigating", APPROVERS,
               needs=("comment",), guards=(_not_admin,), apply=_apply_reject,
               event="decision.rejected"),
    Transition("complete", ("approved",), "*", frozenset({"system"}),
               apply=_apply_after_approval, event="case.state_changed"),
    Transition("mark_ready", ("sar_drafting",), "sar_ready", frozenset({"mlro"}), star=True,
               event="sar.marked_ready"),
    Transition("record_filing", ("sar_ready",), "sar_filed", frozenset({"mlro"}), star=True,
               needs=("external_ref", "filed_at"), apply=_apply_filing,
               event="sar.filing_recorded"),
    Transition("withdraw", ("sar_ready",), "closed", frozenset({"mlro"}), star=True,
               needs=("reason",), apply=_apply_withdraw, event="sar.withdrawn"),
    Transition("close", ("sar_filed",), "closed", frozenset({"mlro", "investigator"}),
               apply=_apply_close, event="case.state_changed"),
    Transition("reopen", ("closed",), "investigating", frozenset({"mlro"}), star=True,
               needs=("reason",), apply=_apply_reopen_case, event="case.reopened"),
    Transition("set_legal_hold", ALL_CASE_STATES, "*", frozenset({"mlro", "admin"}),
               needs=("on",), apply=_apply_legal_hold, event="case.legal_hold_set"),
])


def star_actions(machine: StateMachine) -> list[str]:
    return sorted({t.action for t in machine.transitions if t.star})


__all__ = ["ALERT_CLOSED_STATES", "ALERT_MACHINE", "ALERT_OPEN_STATES", "APPROVERS",
           "Actor", "ApprovalPolicy", "BANDS", "CASE_MACHINE", "CASE_OPEN_STATES", "Context",
           "MatrixApprovalPolicy", "SANCTIONS_ALLOWED_OUTCOMES", "SAR_OUTCOMES", "SYSTEM",
           "StateMachine", "TIER_RANK", "Transition", "TransitionRefused", "star_actions"]
