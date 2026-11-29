"""Whether a deploy asks a person first — the ONE answer both deploy paths read.

Two ways a deploy runs without opening a decision of its own, and no others:

  * THE WORKFLOW'S GATE ALREADY ASKED. A Deploy step a person approved at its gate has had its
    approval; the deployment it starts runs under that decision. HelpDesk's run asked twice —
    the step's gate, then the deployment's own card — and the second card sat in Approvals while
    the step looked approved. The runner passes the gate's decision EXPLICITLY; it is accepted
    only when it is approved, is a released deploy step's own gate, and has not already
    approved another deployment (no replay).
  * THE ENVIRONMENT'S POLICY SAYS SO. deployment_environment_policies.requires_approval, which
    nothing used to read. No row means ask; production asks unless someone set otherwise.

Either way the deployment still goes through its ChangeSet, reservation and receipt; only the
person's card is skipped, and who answered is recorded: the gate's approver, or
"policy:<policy id>" with the person who set the policy.

A PROMISE OUTRANKS A POLICY (D2, 2026-10-18). A HelpDesk "Add a feature" run said "Deploy —
Ships only when you say yes" and "Nothing deploys without your approval", and the staging
policy (set 2026-10-12 to ship without asking) deployed it with nobody asked. The words and the
behaviour came from two places. Now both come from here:

  * A workflow's Deploy step PROMISES A PERSON — the risk floor makes it manual, and the builder,
    the plan and the composer all say a person approves it. The environment's policy never
    answers for such a step: not at its gate, and not on the deployment it starts
    (`person_required`).
  * Only a step that says so — `approval.follows_policy: true` — lets the environment's policy
    decide, and then every surface says what the policy will do (`step_answer().says`): "Ships
    automatically under your staging policy" when it will, "Ships only when you say yes" when it
    asks. A deploy nobody promised anything about (a chat or Infra deploy) follows the policy.

PRODUCTION ALWAYS ASKS (BOSSAPP-1528, threat model R9). An environment policy never answers for a
deploy whose target (or environment) resolves to production by the one resolver
(services/production.py; an unlabelled remote is production): not for a stack deploy, a host
deploy, a config deploy or a removal. Setting `requires_approval=false` for such an environment is
refused, and a row set before this rule is inert. The ONE way a production deploy runs without its
own card is a BREAK-GLASS grant (services/break_glass.py) for the person starting it, carrying
`BREAK_GLASS_PERMISSION` exactly: granted by someone who manages members, expiring, opening a
postmortem task, and recorded on the deployment (`deployment.approved_without_asking` with
source `break_glass` and the grant).
"""
from __future__ import annotations

import json
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .core import emit_event, now_utc


#: The step-level opt-in to the environment's policy (`approval.follows_policy`). Absent means
#: the step promises a person, which is what every surface already says about a Deploy step.
FOLLOWS_POLICY = "follows_policy"

#: The break-glass permission that lets a production deploy run without its card (audited,
#: expiring). A wildcard grant never covers it.
BREAK_GLASS_PERMISSION = "deploy:production_without_approval"

#: What a surface says about a deploy a person approves.
PERSON_SAYS = "Ships only when you say yes"
#: What a surface says about a deploy dev autonomy ships (BOSSAPP-1441).
AUTONOMY_SAYS = "Ships automatically: not production"


def policy_says(environment: Any) -> str:
    """What a surface says about a deploy the environment's policy ships without asking."""
    return f"Ships automatically under your {_environment(environment) or 'environment'} policy"


def _environment(environment: Any) -> str:
    return str(environment or "").strip().lower().replace(" ", "_")


def deploy_policy(connection: Connection, project_id: str, environment: Any) -> dict[str, Any]:
    """{requires_approval, policy_id, set_by, set_at, note} for `environment`. Default: ask."""
    env = _environment(environment)
    row = connection.execute(
        text("SELECT id, requires_approval, created_by, metadata, updated_at "
             "FROM deployment_environment_policies WHERE project_id = :p AND environment = :e "
             "AND status = 'active'"), {"p": project_id, "e": env}).mappings().first()
    if not row:
        return {"environment": env, "requires_approval": True, "policy_id": None,
                "set_by": None, "set_at": None, "note": None}
    meta = row["metadata"] if isinstance(row["metadata"], dict) else json.loads(
        row["metadata"] or "{}")
    return {"environment": env, "requires_approval": bool(row["requires_approval"]),
            "policy_id": row["id"],
            "set_by": meta.get("approval_set_by") or row["created_by"],
            "set_at": meta.get("approval_set_at") or (row["updated_at"].isoformat()
                                                     if row["updated_at"] else None),
            "note": meta.get("note")}


def production_verdict(connection: Connection, project_id: str, environment: Any,
                       target_id: Optional[str] = None) -> Any:
    """Is this deploy production? The target's verdict when one is named, else the project's
    environment of that name (services/production.py: unknown means production)."""
    from . import production

    if str(target_id or "").strip():
        return production.resolve_target(connection, target_id)
    return production.resolve_project_environment(connection, project_id, environment)


class ProductionAlwaysAsks(ValueError):
    """A policy that would ship to production without asking (BOSSAPP-1528)."""


def refuse_unasked_production(connection: Connection, project_id: str, environment: Any,
                              requires_approval: Any) -> None:
    """THE WRITE SIDE of "production always asks": a policy that skips the card is refused for an
    environment that resolves to production. Both policy writers call it."""
    if requires_approval is not False:
        return
    verdict = production_verdict(connection, project_id, environment)
    if verdict.prod:
        raise ProductionAlwaysAsks(
            f"A deploy to {_environment(environment) or 'this environment'} always asks a person: "
            f"it is {verdict.words}. Production deploys cannot skip their approval card. If this "
            "environment is not production, set its target's tier in Infra › Deploys; in an "
            f"emergency, a break-glass grant with {BREAK_GLASS_PERMISSION} lets one person "
            "deploy without the card until it expires.")


def set_approval_policy(connection: Connection, *, project_id: str, environment: Any,
                        requires_approval: bool, actor: str,
                        note: Optional[str] = None) -> dict[str, Any]:
    """Set ONLY whether `environment` asks before a deploy; every other rule of an existing
    policy is kept. Records who and when, and says so in an event."""
    env = _environment(environment)
    if not env:
        raise ValueError("environment is required")
    if not actor:
        raise ValueError("a person sets a deploy policy")
    refuse_unasked_production(connection, project_id, env, bool(requires_approval))
    stamp = {"approval_set_by": actor, "approval_set_at": now_utc().isoformat(),
             **({"note": note.strip()[:300]} if note and note.strip() else {})}
    policy_id = f"deppol_{project_id}_{env}"
    connection.execute(
        text("""
            INSERT INTO deployment_environment_policies
                (id, project_id, environment, requires_approval, status, created_by, metadata)
            VALUES (:id, :p, :e, :ra, 'active', :by, CAST(:m AS JSONB))
            ON CONFLICT (project_id, environment) DO UPDATE
            SET requires_approval = EXCLUDED.requires_approval,
                status = 'active',
                metadata = COALESCE(deployment_environment_policies.metadata, '{}'::jsonb)
                           || EXCLUDED.metadata,
                updated_at = now()
        """), {"id": policy_id, "p": project_id, "e": env, "ra": bool(requires_approval),
               "by": actor, "m": json.dumps(stamp)})
    policy = deploy_policy(connection, project_id, env)
    emit_event(connection, project_id, "deployment_environment_policy.approval_set", actor,
               "deployment_environment_policy", str(policy["policy_id"]),
               {"environment": env, "requires_approval": bool(requires_approval),
                "note": stamp.get("note")})
    return policy


def _by_a_person(connection: Connection, project_id: str, approved_by: Any) -> bool:
    """WHERE ONLY A PERSON MAY ANSWER (production configuration): a gate counts only when a
    person released it — never an agent, a policy or a timeout."""
    from .agent_identity import is_person

    return is_person(str(approved_by or ""), connection, project_id)


def _gate_used(connection: Connection, decision_id: str) -> bool:
    """Once: a gate approves ONE deployment. A second deployment naming it asks again."""
    return connection.execute(
        text("SELECT 1 FROM deployment_runs WHERE decision_id = :d "
             "UNION ALL SELECT 1 FROM stack_deployments WHERE decision_id = :d "
             "UNION ALL SELECT 1 FROM deployment_gate_uses WHERE decision_id = :d LIMIT 1"),
        {"d": decision_id}).first() is not None


def _claim_gate(connection: Connection, project_id: str, gate: dict[str, Any], *,
                target_id: Optional[str], bundle_sha256: Optional[str]) -> bool:
    """ONE USE, BY CONSTRAINT (BOSSAPP-1172): the gate's decision is the primary key of its use,
    so two plans racing on one gate cannot both ship under it. Records where it went (target)
    and what (bundle). In the plan's own transaction: a refused plan gives the claim back."""
    with connection.begin_nested():
        claimed = connection.execute(
            text("INSERT INTO deployment_gate_uses (decision_id, project_id, workflow_run_id, "
                 "step_id, capability, target_id, bundle_sha256) VALUES (:d, :p, :r, :s, :c, "
                 ":t, :b) ON CONFLICT (decision_id) DO NOTHING RETURNING decision_id"),
            {"d": gate["decision_id"], "p": project_id, "r": gate.get("run_id"),
             "s": gate.get("step_id"), "c": gate.get("capability"), "t": target_id,
             "b": bundle_sha256}).scalar()
    return claimed is not None


def released_gate(connection: Connection, project_id: str, decision_id: Optional[str], *,
                  capability: str, run_id: str,
                  bundle_sha256: Optional[str] = None) -> Optional[dict[str, Any]]:
    """The step's released gate as the RUNNER sees it, on the transaction that released it
    (BOSSAPP-1172), bound to THIS run, THIS capability and (when the step knows it) THIS
    bundle. A config tool plans in a transaction of its own, which cannot see the release yet;
    the runner hands it this through the step's trusted values (registry.TRUSTED_STEP_ARGS),
    never as an argument anybody could write."""
    if not decision_id or not run_id:
        return None
    gate = _gate_approval(connection, project_id, str(decision_id), capabilities=(capability,),
                          run_id=run_id)
    if gate and bundle_sha256:
        gate["bundle_sha256"] = str(bundle_sha256)
    return gate


#: The step capabilities whose released gate approves the deployment the step starts: one card
#: per deployment, not a step gate and then the deployment's own (BOSSAPP-1172).
GATED_DEPLOYS = ("deploy", "config_deploy", "promote_config", "rollback_config")


def _gate_approval(connection: Connection, project_id: str, decision_id: str, *,
                   person_only: bool = False, capabilities: tuple[str, ...] = ("deploy",),
                   run_id: Optional[str] = None) -> Optional[dict[str, Any]]:
    """A step's released gate that may approve a deployment: approved, released for this very
    decision, on a step of one of `capabilities` — and of workflow run `run_id` when named."""
    row = connection.execute(
        text("SELECT status, approved_by FROM decisions WHERE id = :d AND project_id = :p"),
        {"d": decision_id, "p": project_id}).mappings().first()
    if not row or row["status"] != "approved":
        return None
    # A DEPLOY STEP'S OWN GATE, released for this very decision — not any approved decision
    # somebody (or a model filling a tool argument) names.
    gate = connection.execute(
        text("SELECT workflow_run_id, step_id, COALESCE(binding_snapshot->'binding'->>'capability', "
             "binding_snapshot->>'capability', '') AS capability "
             "FROM workflow_step_runs WHERE project_id = :p AND decision_id = :d "
             "AND binding_snapshot->>'released_for' = :d "
             "AND COALESCE(binding_snapshot->'binding'->>'capability', "
             "             binding_snapshot->>'capability', '') = ANY(:caps) "
             "AND (CAST(:r AS TEXT) IS NULL OR workflow_run_id = :r) LIMIT 1"),
        {"p": project_id, "d": decision_id, "caps": list(capabilities), "r": run_id}
    ).mappings().first()
    if gate is None:
        return None
    if person_only and not _by_a_person(connection, project_id, row["approved_by"]):
        return None
    if _gate_used(connection, decision_id):
        return None
    return {"source": "gate", "decision_id": decision_id,
            "approved_by": str(row["approved_by"] or "unknown"),
            "run_id": str(gate["workflow_run_id"]), "step_id": str(gate["step_id"]),
            "capability": str(gate["capability"])}


#: Steps that ship to an environment and may follow its policy: a Deploy, and a config deploy
#: (BOSSAPP-1172). Promotions and rollbacks never follow one (production is a person's).
_POLICY_DEPLOYS = ("deploy", "config_deploy")


def _is_deploy(spec_step: Any) -> bool:
    binding = spec_step.get("binding") if isinstance(spec_step, dict) else None
    return isinstance(binding, dict) and binding.get("capability") in _POLICY_DEPLOYS


def follows_policy(spec_step: Any) -> bool:
    """This Deploy step said the environment's policy may answer for it."""
    if not _is_deploy(spec_step):
        return False
    approval = spec_step.get("approval") if isinstance(spec_step.get("approval"), dict) else {}
    return approval.get(FOLLOWS_POLICY) is True


def promises_a_person(spec_step: Any) -> bool:
    """A Deploy step a person approves, whatever the environment's policy allows."""
    return _is_deploy(spec_step) and not follows_policy(spec_step)


def step_asks(spec_step: Any) -> bool:
    """The step's author set it to ask a person ("manual"): a stop a person set."""
    approval = spec_step.get("approval") if isinstance(spec_step, dict) else None
    return isinstance(approval, dict) and str(approval.get("mode") or "").strip().lower() == "manual"


def step_target_id(spec_step: Any, run_input: Any = None) -> str:
    """The deployment target a deploy step names (its own literal `target_id`, else the run's)."""
    binding = (spec_step.get("binding") if isinstance(spec_step, dict) else None) or {}
    wired = (binding.get("inputs") or {}).get("target_id")
    if isinstance(wired, str) and wired.strip():
        return wired.strip()
    if isinstance(run_input, dict) and str(run_input.get("target_id") or "").strip():
        return str(run_input["target_id"]).strip()
    return ""


def step_environment(spec_step: Any, run_input: Any = None) -> str:
    """Where a deploy step ships: its own literal `environment`, the run's, else staging (the
    deploy tool's own default)."""
    binding = (spec_step.get("binding") if isinstance(spec_step, dict) else None) or {}
    wired = (binding.get("inputs") or {}).get("environment")
    if isinstance(wired, str) and wired.strip():
        return wired.strip()
    if isinstance(run_input, dict) and str(run_input.get("environment") or "").strip():
        return str(run_input["environment"]).strip()
    return "staging"


def step_answer(connection: Connection, project_id: str, spec_step: Any,
                run_input: Any = None) -> dict[str, Any]:
    """WHO ANSWERS FOR THIS DEPLOY STEP, and the words for it — the one answer the runner acts
    on and every surface shows. {who: "you" | "policy", environment, policy_id, says}."""
    env = step_environment(spec_step, run_input)
    # DEV AUTONOMY FIRST (BOSSAPP-1441): a deploy whose target is resolved NOT production ships
    # without asking when the project's policy acts in development — and every surface says so,
    # so the words and the behaviour come from the same place (D2). Not when the step's author
    # set it to ask (a stop a person set), and the step's own target wins over its environment.
    try:
        from . import autonomy_policy, production

        target_id = step_target_id(spec_step, run_input)
        verdict = (production.resolve_target(connection, target_id) if target_id
                   else production.resolve_project_environment(connection, project_id, env))
        if not verdict.prod and not step_asks(spec_step) \
                and autonomy_policy.load(connection, project_id).dev_acts:
            return {"who": "agent", "environment": _environment(env), "policy_id": None,
                    "promised": False, "says": AUTONOMY_SAYS, "verdict": verdict.as_dict()}
    except Exception:  # noqa: BLE001 — unknown: the person's answer, as before
        pass
    policy: dict[str, Any] = {}
    if follows_policy(spec_step):
        try:
            # PRODUCTION ALWAYS ASKS (BOSSAPP-1528): no policy answers for it, so none is read.
            if not production_verdict(connection, project_id, env,
                                      step_target_id(spec_step, run_input) or None).prod:
                policy = deploy_policy(connection, project_id, env)
        except Exception:  # noqa: BLE001 — unknown means ask
            policy = {}
    ships = bool(policy.get("policy_id")) and policy.get("requires_approval") is False
    return {"who": "policy" if ships else "you", "environment": _environment(env),
            "policy_id": policy.get("policy_id") if ships else None,
            "promised": promises_a_person(spec_step),
            "says": policy_says(env) if ships else PERSON_SAYS}


def pre_approval(connection: Connection, project_id: str, environment: Any, *,
                 gate_decision_id: Optional[str] = None,
                 person_required: bool = False,
                 gate_by_person: bool = False,
                 released: Optional[dict[str, Any]] = None,
                 gate_capability: Optional[str] = None,
                 gate_run_id: Optional[str] = None,
                 target_id: Optional[str] = None,
                 bundle_sha256: Optional[str] = None,
                 actor: Optional[str] = None) -> Optional[dict[str, Any]]:
    """How this deploy is already approved — {source, decision_id, approved_by, policy?} — or
    None, when a person must be asked. The gate first (it is a person's answer), then policy.

    `person_required`: the workflow step that started this deploy promised a person
    (promises_a_person), so only a person's answer counts — never the environment's policy.

    A CONFIG DEPLOYMENT'S GATE (BOSSAPP-1172), `gate_capability` set: only a gate of that
    capability on workflow run `gate_run_id` counts, it is CLAIMED once by constraint
    (deployment_gate_uses, with the target and bundle it shipped), and a gate the runner
    recorded a bundle for approves only that bundle. `gate_by_person` (production
    configuration): ONLY the runner's verified `released` gate counts, and only when a person
    released it — a decision id passed as an argument is never production's answer.

    PRODUCTION (BOSSAPP-1528): the environment's policy never answers for a deploy whose
    `target_id` (else `environment`) resolves to production; only a person's gate, or a
    break-glass grant for `actor` (the person starting the deploy), does."""
    if gate_capability is not None:
        found = None
        if released and released.get("source") == "gate" and released.get("decision_id") \
                and released.get("capability") == gate_capability and gate_run_id \
                and released.get("run_id") == gate_run_id \
                and (not released.get("bundle_sha256") or not bundle_sha256
                     or released["bundle_sha256"] == bundle_sha256) \
                and not _gate_used(connection, str(released["decision_id"])) \
                and (not gate_by_person or _by_a_person(connection, project_id,
                                                        released.get("approved_by"))):
            found = dict(released)
        elif gate_decision_id and gate_run_id and not gate_by_person:
            found = _gate_approval(connection, project_id, str(gate_decision_id),
                                   capabilities=(gate_capability,), run_id=gate_run_id)
        if found and _claim_gate(connection, project_id, found, target_id=target_id,
                                 bundle_sha256=bundle_sha256):
            return {"source": "gate", "decision_id": str(found["decision_id"]),
                    "approved_by": str(found.get("approved_by") or "unknown")}
    elif gate_decision_id:
        # BOSSAPP-1481: generic deploy path uses the same atomic one-use claim row
        # (deployment_gate_uses PK + ON CONFLICT) bound to run + capability + target.
        found = _gate_approval(
            connection,
            project_id,
            str(gate_decision_id),
            person_only=gate_by_person,
            capabilities=("deploy",),
            run_id=gate_run_id,
        )
        if found and _claim_gate(
            connection,
            project_id,
            found,
            target_id=target_id,
            bundle_sha256=bundle_sha256,
        ):
            return {k: found[k] for k in ("source", "decision_id", "approved_by")}
    if person_required:
        return None
    verdict = production_verdict(connection, project_id, environment, target_id)
    if verdict.prod:
        grant = _break_glass(connection, project_id, actor)
        if grant is None:
            return None
        return {"source": "break_glass", "decision_id": None,
                "approved_by": f"break_glass:{grant['id']}", "break_glass": grant,
                "verdict": verdict.as_dict()}
    policy = deploy_policy(connection, project_id, environment)
    if policy["requires_approval"] or not policy["policy_id"]:
        return None
    return {"source": "policy", "decision_id": None,
            "approved_by": f"policy:{policy['policy_id']}", "policy": policy}


def _break_glass(connection: Connection, project_id: str,
                 actor: Optional[str]) -> Optional[dict[str, Any]]:
    """The person's active break-glass grant for a production deploy without its card. Only a
    PERSON starting the deploy holds one (agent_identity.is_person): an agent never does."""
    from .agent_identity import is_person
    from .break_glass import active_grant

    who = str(actor or "").strip()
    if not who or not is_person(who, connection, project_id):
        return None
    try:
        with connection.begin_nested():
            return active_grant(connection, project_id, who, BREAK_GLASS_PERMISSION)
    except Exception:  # noqa: BLE001 — no grant table: no break-glass, so the card asks
        return None


def record_pre_approval(connection: Connection, project_id: str, approval: dict[str, Any], *,
                        entity_type: str, entity_id: str, actor: str) -> None:
    """The event that says a deployment ran without a card of its own, and on whose say-so."""
    policy = approval.get("policy") or {}
    emit_event(connection, project_id, "deployment.approved_without_asking", actor,
               entity_type, entity_id,
               {"source": approval["source"], "decision_id": approval.get("decision_id"),
                "approved_by": approval["approved_by"],
                **({"policy_id": policy.get("policy_id"), "policy_set_by": policy.get("set_by"),
                    "policy_set_at": policy.get("set_at"), "environment": policy.get("environment")}
                   if policy else {}),
                **({"break_glass_grant_id": approval["break_glass"]["id"],
                    "break_glass_expires_at": approval["break_glass"].get("expires_at"),
                    "break_glass_reason": approval["break_glass"].get("reason"),
                    "verdict": approval.get("verdict")}
                   if approval.get("break_glass") else {})})
    if approval.get("break_glass"):
        emit_event(connection, project_id, "break_glass.used", actor, "break_glass_grant",
                   str(approval["break_glass"]["id"]),
                   {"permission": BREAK_GLASS_PERMISSION, "entity_type": entity_type,
                    "entity_id": entity_id, "expires_at": approval["break_glass"].get("expires_at")})
