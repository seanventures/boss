"""THE GATES A WORKFLOW BOSS DESIGNED OR FORKED CAN NEVER DROP (BOSSAPP-1571, T8;
docs/design/DYNAMIC_WORKFLOW_DESIGN.md §3.2).

A workflow BOSS drafts for a brief — a fork of a standard with steps added, or one a design
meeting agreed — carries a marker (`MARKER`, kept in the spec so it travels with the definition
into the library and onto every later edit). `mandatory_gate_problems(spec)` is the ONE check of
what such a workflow must keep, and it runs inside `workflows.spec_problems`, the collector the
editor's Check and `publish_version` both read, and again at `start_run`. No path skips it, and
all three say the same words.

The rules, each a problem when broken:

  code         An ALLOWLIST: code changes only through governed build steps (build,
               retry_build, security_fix, plrr), which run review and the tests; every other
               step must be a control step, an allowlisted read-only or governed built-in, a
               release, the merge, or an agent / custom step scoped only to read-only skills
               (no MCP, no unscoped agent). Unknown is refused. A skill nobody holds is a
               `grant` problem: listed on a draft, refused at publish and start.
  quality_bar  The workflow may not carry a quality bar (or per-gate map) that lowers the
               project's. Stricter is allowed.
  acceptance   Every build is followed by an acceptance step, and that acceptance comes before
               every release a person signs that the build reaches (a non-production release that
               follows the environment's policy may come first: acceptance can check it there).
  security     When the brief (or the fit check) flags auth, personal data, payments or regulated
               data, a security review or scan comes before any release.
  approval     A release (deploy, config deploy, promote config, publish) is never `auto`, and
               follows the environment's policy only on a target named as not production.
  merge        A person merges: a `merge` step stops for a person (`approval.mode = manual`); the
               normalised default for it, `auto`, is refused.
  fork         A fork keeps every gate of its base: each decision step, each approval block and
               each approver_role.

WHO IS JUDGED is read from PROVENANCE, not the spec: `provenance_marker` rebuilds the marker
from the definition's `workflow_design_drafts` row (or a copy's `forked_from`), and
`publish_version` and `start_run` put it back, so stripping it never skips these gates. A spec
nobody designed (a standard, a person's own workflow) is not judged here.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Optional

#: The spec key that marks a workflow BOSS designed or forked. Part of the spec on purpose: it
#: travels into the library with the definition and onto every edit a person makes later.
MARKER = "designed_by_boss"
ORIGINS = ("designed", "forked")

#: The only steps that may change code: each runs as a governed build (review and the tests,
#: quality_bar's floor). Acceptance must follow each one.
BUILD_CAPABILITIES = frozenset({"build", "retry_build", "security_fix", "plrr"})
#: A build's own governed second pass: it adds tests on the same branch under the same gates
#: (two_pass), after the first pass was accepted. Allowed, and needs no acceptance of its own.
GOVERNED_PASSES = frozenset({"more_tests"})
#: Steps that put work in front of people or production. Each one is a person's decision.
RELEASE_CAPABILITIES = frozenset({"deploy", "config_deploy", "promote_config", "redeploy",
                                  "social_publish"})
#: THE ALLOWLIST: built-in steps a designed workflow may add because they only read, report,
#: ask a person or run under BOSS's own governance. Anything not here (and not a build, a
#: release or the merge) is refused — unknown is refused, never assumed safe.
READ_OR_GOVERNED = frozenset({
    "research", "meeting", "spec_review", "architecture", "review", "test", "report", "preview",
    "ux_review", "release_approval", "security_review", "security_scan", "security_panel",
    "security_decide", "security_rereview", "security_report", "acceptance", "monitor",
    "notify", "document", "smoke_test", "contract_test", "wait_for_ci", "cost_check",
    "teardown_preview", "investigate_incident", "verify_recovery", "incident_report",
    # Puts back the last good config after a failed promote: recovery, not a release.
    "rollback_config"})
#: Step kinds that only route, wait or ask: no effect of their own.
CONTROL_KINDS = frozenset({"decision", "timer", "condition", "parallel", "join", "for_each",
                           "bounded_loop"})
#: The most a skill an agent step (or a custom step) is scoped to may be: read-only.
READ_ONLY_TIER = 0
#: What a skill with no declared tier counts as: not read-only.
UNKNOWN_TIER = 99
#: What may follow the environment's policy (no person) — only on a non-production target.
POLICY_CAPABILITIES = frozenset({"deploy", "config_deploy"})
NON_PRODUCTION = frozenset({"staging", "preview", "dev", "development", "test", "qa",
                            "sandbox", "demo"})
ACCEPTANCE = "acceptance"
SECURITY_CAPABILITIES = frozenset({"security_review", "security_scan"})
MERGE = "merge"

#: What a brief can flag that makes a security review mandatory, and the words that flag it.
RISK_WORDS: dict[str, tuple[str, ...]] = {
    "auth": ("login", "logins", "log in", "sign in", "sign-in", "signin", "sign up",
             "authentication", "authorization", "auth", "session", "sessions", "password",
             "passwords", "oauth", "sso", "2fa", "mfa"),
    "personal data": ("pii", "personal data", "personal information", "gdpr", "ccpa", "ssn",
                      "date of birth", "health record", "health records", "patient"),
    "payments": ("payment", "payments", "checkout", "billing", "credit card", "card number",
                 "card data"),
    "regulated data": ("regulated", "regulation", "regulatory", "hipaa", "pci", "sox",
                       "compliance", "auditor", "auditors", "kyc", "aml"),
}
#: A fit check's missing item that is itself a security need flags the brief too.
_RISK_MISSING = re.compile(r"security|pii|privacy|auth", re.I)


# ── marking a spec ──────────────────────────────────────────────────────────────────────────

def risk_flags(brief: Any, missing: Iterable[Any] = ()) -> list[str]:
    """What the brief (and the fit check's missing list) flags, in the words a person reads:
    auth, personal data, payments, regulated data. Deterministic; [] when nothing does."""
    words = " ".join(str(brief or "").lower().split())
    found = [flag for flag, terms in RISK_WORDS.items()
             if any(re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", words) for t in terms)]
    if any(_RISK_MISSING.search(str(m or "")) for m in missing or ()) and not found:
        found.append("a security need the fit check found")
    return found


def _cap(step: Mapping[str, Any]) -> str:
    binding = step.get("binding") if isinstance(step.get("binding"), Mapping) else {}
    return str(binding.get("capability") or "") if step.get("kind", "capability") == "capability" \
        else ""


def _approval(step: Mapping[str, Any]) -> Mapping[str, Any]:
    return step.get("approval") if isinstance(step.get("approval"), Mapping) else {}


def _is_gate_capability(cap: str) -> bool:
    if not cap:
        return False
    try:
        from .workflow_capabilities import CAPABILITIES

        found = CAPABILITIES.get(cap)
        return bool(found is not None and found.is_gate)
    except Exception:  # noqa: BLE001
        return False


def base_gates(spec: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every gate of a base workflow, as the fork superset rule compares them: each decision
    step, each step with an approval block (its mode, approver_role and policy), and each gate
    capability (a spec review, a release approval)."""
    out: list[dict[str, Any]] = []
    for step in _steps(spec):
        approval = _approval(step)
        cap = _cap(step)
        if step.get("kind") != "decision" and not approval and not _is_gate_capability(cap):
            continue
        gate = {"id": str(step["id"]), "kind": str(step.get("kind") or "capability"),
                "capability": cap or None,
                "approval_mode": str(approval.get("mode") or "").lower() or None,
                "approver_role": str(approval.get("approver_role") or "") or None,
                "follows_policy": bool(approval.get("follows_policy"))}
        # SEPARATION OF DUTIES is part of the gate (workflows.separation_of_duties_refusal): a
        # gate answered by somebody other than whoever approved `distinct_from` stays so. Only
        # recorded when present, so a gate without it keeps the marker it always had.
        distinct = _distinct_from(approval)
        if distinct:
            gate["distinct_from"] = distinct
        out.append(gate)
    return out


def _distinct_from(approval: Mapping[str, Any]) -> list[str]:
    raw = approval.get("distinct_from") or []
    if isinstance(raw, str):
        raw = [raw]
    return sorted({str(d).strip() for d in raw if isinstance(d, str) and d.strip()}) \
        if isinstance(raw, (list, tuple)) else []


def step_shape(step: Mapping[str, Any]) -> str:
    """What a step IS (its kind and binding, not its edges or wiring): a base step a fork keeps
    unchanged has the same shape, and is the standard's own, so the allowlist does not judge it."""
    import hashlib
    import json

    binding = step.get("binding") if isinstance(step.get("binding"), Mapping) else {}
    what = {"kind": step.get("kind") or "capability",
            "capability": binding.get("capability"), "custom_step": binding.get("custom_step"),
            "agent_work": bool(binding.get("agent_work")),
            "skills": sorted(str(x) for x in binding.get("skills") or []),
            "mcp": sorted(str(x) for x in binding.get("mcp") or [])}
    return hashlib.sha256(json.dumps(what, sort_keys=True).encode()).hexdigest()[:16]


def mark(spec: dict[str, Any], *, origin: str, risk: Iterable[str] = (),
         base_key: Optional[str] = None, base_version_id: Optional[str] = None,
         base_spec: Optional[Mapping[str, Any]] = None, brief_hash: Optional[str] = None
         ) -> dict[str, Any]:
    """The spec with BOSS's marker: who made it (designed / forked), from what base, the base's
    gates (a fork must keep them) and the brief's risk flags (a security review is then a must).
    Stable for the same inputs, so publishing it twice is one version (content_hash)."""
    if origin not in ORIGINS:
        raise ValueError(f"origin must be one of {ORIGINS}")
    marker: dict[str, Any] = {"origin": origin, "risk": sorted({str(r) for r in risk if r})}
    if base_key:
        marker["base"] = str(base_key)
    if base_version_id:
        marker["base_version_id"] = str(base_version_id)
    if origin == "forked" and base_spec is not None:
        marker["base_gates"] = base_gates(base_spec)
        marker["base_steps"] = {str(s["id"]): step_shape(s) for s in _steps(base_spec)}
    if brief_hash:
        marker["brief_hash"] = str(brief_hash)
    return {**spec, MARKER: marker}


def marker_of(spec: Any) -> Optional[dict[str, Any]]:
    marker = spec.get(MARKER) if isinstance(spec, Mapping) else None
    return dict(marker) if isinstance(marker, Mapping) else None


# ── the graph ───────────────────────────────────────────────────────────────────────────────

def _steps(spec: Any) -> list[dict[str, Any]]:
    steps = spec.get("steps") if isinstance(spec, Mapping) else None
    return [s for s in steps or [] if isinstance(s, dict) and s.get("id")]


def _targets(step: Mapping[str, Any]) -> list[str]:
    from .workflows import _targets as targets  # the runtime's own edges

    return [t for t in targets(dict(step)) if t]


def _reach(steps: list[dict[str, Any]]) -> dict[str, set[str]]:
    """{step_id: every step a run can reach after it} (forward closure over the runtime edges)."""
    edges = {str(s["id"]): set(_targets(s)) for s in steps}
    out: dict[str, set[str]] = {}
    for start in edges:
        seen: set[str] = set()
        queue = list(edges[start])
        while queue:
            node = queue.pop()
            if node in seen:
                continue
            seen.add(node)
            queue.extend(edges.get(node, ()))
        seen.discard(start)
        out[start] = seen
    return out


# ── the check ───────────────────────────────────────────────────────────────────────────────

def _problem(step_id: Optional[str], field: str, detail: str) -> dict[str, Any]:
    from .workflows import problem

    return problem(step_id, field, detail)


def _agent_scope(step: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    binding = step.get("binding") if isinstance(step.get("binding"), Mapping) else {}
    skills = [str(s).lower() for s in binding.get("skills") or [] if s]
    mcp = [str(m).lower() for m in binding.get("mcp") or [] if m]
    return skills, mcp


def _not_governed(step_id: str) -> dict[str, Any]:
    return _problem(step_id, "binding",
                    f"step '{step_id}' is not known to be read-only or governed, so it could "
                    "change code outside a build step and skip review and tests.")


def _allowlist_problems(steps: list[dict[str, Any]], marker: Mapping[str, Any],
                        context: Optional[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """THE ALLOWLIST (code only through builds): every step a designed workflow adds is a
    control step, an allowlisted built-in, a build, a release, a merge, or an agent / custom
    step scoped ONLY to skills known to be read-only. A fork's unchanged base steps are its
    standard's own and are not judged here. Unknown is refused."""
    skills = dict((context or {}).get("skills") or {})
    custom = dict((context or {}).get("custom_steps") or {})
    base = dict(marker.get("base_steps") or {}) if marker.get("origin") == "forked" else {}
    out: list[dict[str, Any]] = []
    for step in steps:
        sid = str(step["id"])
        if base.get(sid) and base[sid] == step_shape(step):
            continue
        kind = str(step.get("kind") or "capability")
        if kind in CONTROL_KINDS:
            continue
        if kind != "capability":
            out.append(_not_governed(sid))
            continue
        binding = step.get("binding") if isinstance(step.get("binding"), Mapping) else {}
        cap = str(binding.get("capability") or "")
        if cap:
            if cap not in (READ_OR_GOVERNED | BUILD_CAPABILITIES | GOVERNED_PASSES
                           | RELEASE_CAPABILITIES | {MERGE}):
                out.append(_not_governed(sid))
            continue
        named: list[str] = []
        if binding.get("custom_step"):
            own = custom.get(str(binding["custom_step"]))
            if not own or own.get("binding_kind") == "mcp_tool" or not own.get("skill_id"):
                out.append(_not_governed(sid))
                continue
            named = [str(own["skill_id"])]
        elif binding.get("agent_work"):
            scoped, mcp = _agent_scope(step)
            if mcp or not scoped:
                # An MCP server's tools, or an unscoped agent's whole holding, cannot be
                # proved read-only.
                out.append(_not_governed(sid))
                continue
            named = scoped
        else:
            out.append(_not_governed(sid))
            continue
        for skill in named:
            tier = skills.get(skill)
            if tier is None:
                out.append(_problem(sid, "grant",
                                    f"step '{sid}' uses the skill '{skill}', which nobody "
                                    "holds; a person grants it in Agent Studio before it "
                                    "runs."))
            elif int(tier) > READ_ONLY_TIER:
                out.append(_not_governed(sid))
                break
    return out


def mandatory_gate_problems(spec: Any, *, project_bar: Any = None,
                            context: Optional[Mapping[str, Any]] = None
                            ) -> list[dict[str, Any]]:
    """Every mandatory gate a BOSS-designed or forked spec breaks, one problem each, in the
    words every door shows (Check, publish, start). [] for a spec BOSS did not draft.

    `context` (`gate_context`): this project's skills by risk tier and its custom steps, which
    the allowlist reads; without it every skill is one nobody holds and every custom step is
    refused. A problem on field `grant` is a skill nobody holds: a draft lists it as a missing
    grant, and publish and start refuse it until a person grants it."""
    marker = marker_of(spec)
    if marker is None:
        return []
    steps = _steps(spec)
    by_id = {str(s["id"]): s for s in steps}
    reach = _reach(steps)
    out: list[dict[str, Any]] = _allowlist_problems(steps, marker, context)

    # quality_bar: never lower the project's bar.
    from . import quality_bar as qb

    if isinstance(spec, Mapping) and (spec.get(qb.SETTING) is not None
                                      or spec.get(qb.OVERRIDES_KEY) is not None):
        if qb.lowers(spec.get(qb.SETTING), spec.get(qb.OVERRIDES_KEY), project_bar):
            out.append(_problem(None, qb.SETTING,
                                "A designed workflow cannot lower the quality bar."))

    builds = [sid for sid, s in by_id.items() if _cap(s) in BUILD_CAPABILITIES]
    acceptances = {sid for sid, s in by_id.items() if _cap(s) == ACCEPTANCE}
    releases = [sid for sid, s in by_id.items() if _cap(s) in RELEASE_CAPABILITIES]

    # acceptance: after every build, and before every release a person signs that the build
    # reaches. A release that follows the environment's policy is the person-less non-production
    # lane (staging, preview: the approval rule below keeps it off production), where acceptance
    # may check the deployed work itself.
    for build in builds:
        after = reach.get(build, set())
        checked = acceptances & after
        released = [r for r in releases if r in after
                    and not _approval(by_id[r]).get("follows_policy")]
        unchecked = [r for r in released
                     if not any(r in reach.get(a, set()) for a in checked)]
        if not checked or unchecked:
            out.append(_problem(build, "acceptance",
                                f"step '{build}': nothing checks the build against the brief "
                                "before release. Add an acceptance step after it, before any "
                                "deploy."))

    # security: a flagged brief gets a security review before release.
    risk = [str(r) for r in marker.get("risk") or [] if r]
    if risk:
        reviews = {sid for sid, s in by_id.items() if _cap(s) in SECURITY_CAPABILITIES}
        what = ", ".join(risk)
        if not reviews:
            out.append(_problem(None, "steps",
                                f"This brief handles {what}; add a security review before "
                                "release."))
        else:
            for release in releases:
                if not any(release in reach.get(r, set()) for r in reviews):
                    out.append(_problem(release, "steps",
                                        f"step '{release}': this brief handles {what}; add a "
                                        "security review before release."))

    # approval: a person releases; the policy answers only off production. A fork may keep a
    # base step's own `follows_policy` (the standard's promise, unchanged): the run-time deploy
    # policy still makes every production deploy ask a person (deploy_policy).
    inherited = {str(g.get("id")) for g in marker.get("base_gates") or []
                 if isinstance(g, Mapping) and g.get("follows_policy")} \
        if marker.get("origin") == "forked" else set()
    for release in releases:
        step = by_id[release]
        approval = _approval(step)
        mode = str(approval.get("mode") or "").lower()
        inputs = (step.get("binding") or {}).get("inputs") or {}
        env = str(inputs.get("environment") or "").strip().lower() \
            if isinstance(inputs, Mapping) and isinstance(inputs.get("environment"), str) else ""
        policy_ok = _cap(step) in POLICY_CAPABILITIES and (env in NON_PRODUCTION
                                                         or release in inherited)
        if mode == "auto" or (approval.get("follows_policy") and not policy_ok):
            out.append(_problem(release, "approval",
                                f"step '{release}' would ship to production without a person."))

    # merge: a person merges.
    for sid, step in by_id.items():
        if _cap(step) == MERGE and str(_approval(step).get("mode") or "").lower() != "manual":
            out.append(_problem(sid, "approval",
                                f"step '{sid}': a person merges. A designed workflow cannot "
                                "merge on its own."))

    # fork: every gate of the base stays.
    if marker.get("origin") == "forked":
        out += removed_gate_problems(marker.get("base_gates") or [], by_id,
                                     who="the fork", base=str(marker.get("base") or
                                                              "its standard"))
    return out


def removed_gate_problems(gates: Iterable[Any], by_id: Mapping[str, Mapping[str, Any]], *,
                          who: str, base: str) -> list[dict[str, Any]]:
    """THE ONE SUPERSET RULE: every gate of `gates` (`base_gates` of a base spec) must still be in
    the spec `by_id` holds — the same step, still a decision, the same gate capability, the same
    approver, never turned to `auto`, never handed to the environment's policy, and still
    answered by a different person than every gate its `distinct_from` names. A fork is held to
    its standard by it, and a person's edit of a draft to the draft the meeting agreed (T9)."""
    out: list[dict[str, Any]] = []
    for gate in gates:
        if not isinstance(gate, Mapping) or not gate.get("id"):
            continue
        gid = str(gate["id"])
        now = by_id.get(gid)
        name = f"the {gid} gate"
        if now is None:
            out.append(_problem(None, "steps", f"{who[:1].upper()}{who[1:]} removes {name} "
                                               f"from {base}."))
            continue
        approval = _approval(now)
        removed = (
            (gate.get("kind") == "decision" and now.get("kind") != "decision")
            or (gate.get("capability") and _cap(now) != gate.get("capability"))
            or (gate.get("approver_role")
                and str(approval.get("approver_role") or "") != gate["approver_role"])
            or (gate.get("approval_mode") != "auto"
                and str(approval.get("mode") or "").lower() == "auto")
            or (not gate.get("follows_policy") and approval.get("follows_policy"))
            or not set(gate.get("distinct_from") or ()) <= set(_distinct_from(approval)))
        if removed:
            out.append(_problem(gid, "approval", f"step '{gid}': {who} removes {name} "
                                                 f"from {base}."))
    return out


def gate_context(connection: Any, project_id: Optional[str]) -> dict[str, Any]:
    """What the allowlist reads from the project: {skills: {skill_id: risk_tier}} for skills an
    agent can run, and {custom_steps: {step_key: {binding_kind, skill_id}}}. Unreadable: empty,
    which only refuses more."""
    out: dict[str, Any] = {"skills": {}, "custom_steps": {}}
    if connection is None or not project_id:
        return out
    try:
        from . import skill_catalogue, workflow_custom_steps

        with connection.begin_nested():
            for sid, e in skill_catalogue.entries(connection, project_id).items():
                if e.get("usable") is not False and e.get("enabled", True) is not False:
                    # A MISSING TIER IS NOT READ-ONLY: it fails closed (review), as an
                    # unknown one does everywhere else (skill_catalogue.UNKNOWN_RISK).
                    tier = e.get("risk_tier")
                    out["skills"][str(sid)] = int(tier) if tier is not None else UNKNOWN_TIER
            for s in workflow_custom_steps.list_steps(connection, project_id):
                if s.get("enabled"):
                    out["custom_steps"][str(s["step_key"])] = {
                        "binding_kind": s.get("binding_kind"), "skill_id": s.get("skill_id")}
    except Exception:  # noqa: BLE001
        pass
    return out


def _definition_row(connection: Any, project_id: str, definition_id: str) -> Optional[dict]:
    from sqlalchemy import text

    row = connection.execute(text(
        "SELECT id, forked_from_version_id FROM workflow_definitions "
        "WHERE id = :d AND project_id = :p"), {"d": definition_id, "p": project_id}
    ).mappings().first()
    return dict(row) if row else None


def provenance_marker(connection: Any, project_id: str, definition_id: Optional[str]
                      ) -> Optional[dict[str, Any]]:
    """THE MARKER FROM PROVENANCE, never from the spec (BOSSAPP-1571 review B1): a definition
    BOSS designed or forked has a `workflow_design_drafts` row; a person's copy of one is
    reached through `forked_from_version_id`. Rebuilt from those rows — origin, base, the base's
    gates and steps, the brief's risk — so a caller who strips the marker from a spec is held
    to it all the same. None for a definition BOSS never designed."""
    from sqlalchemy import text

    seen: set[str] = set()
    current = str(definition_id or "")
    for _ in range(6):
        if not current or current in seen:
            return None
        seen.add(current)
        row = connection.execute(text(
            "SELECT origin, brief, fit, nearest_standard, forked_from_version_id "
            "FROM workflow_design_drafts WHERE workflow_definition_id = :d "
            "ORDER BY created_at DESC LIMIT 1"), {"d": current}).mappings().first()
        if row:
            fit = row["fit"] if isinstance(row["fit"], list) else []
            missing = [m for f in fit[:1] if isinstance(f, Mapping) for m in f.get("missing") or []]
            base_spec = None
            if row["forked_from_version_id"]:
                raw = connection.execute(text(
                    "SELECT spec FROM workflow_versions WHERE id = :v AND project_id = :p"),
                    {"v": row["forked_from_version_id"], "p": project_id}).scalar()
                base_spec = raw if isinstance(raw, Mapping) else None
            origin = row["origin"] if row["origin"] in ORIGINS else "designed"
            marked = mark({}, origin=origin, risk=risk_flags(row["brief"], missing),
                          base_key=row["nearest_standard"],
                          base_version_id=row["forked_from_version_id"],
                          base_spec=base_spec if origin == "forked" else None)
            return marked[MARKER]
        definition = _definition_row(connection, project_id, current)
        source = (definition or {}).get("forked_from_version_id")
        if not source:
            return None
        current = str(connection.execute(text(
            "SELECT workflow_definition_id FROM workflow_versions WHERE id = :v"),
            {"v": source}).scalar() or "")
    return None


def made_by_boss(connection: Any, project_id: str, definition_id: Optional[str]) -> bool:
    try:
        with connection.begin_nested():
            return provenance_marker(connection, project_id, definition_id) is not None
    except Exception:  # noqa: BLE001 — unreadable provenance: treat it as BOSS's (stricter)
        return True


def project_bar(connection: Any, project_id: Optional[str]) -> Any:
    """The project's quality bar as `mandatory_gate_problems` compares against it. Unreadable:
    None, which reads as the default bar."""
    if connection is None or not project_id:
        return None
    try:
        from ..config import get_settings
        from . import project_settings
        from .quality_bar import SETTING

        with connection.begin_nested():
            return project_settings.effective(connection, project_id, get_settings(), SETTING)
    except Exception:  # noqa: BLE001
        return None


__all__ = ["MARKER", "base_gates", "mandatory_gate_problems", "mark", "marker_of",
           "project_bar", "risk_flags"]
