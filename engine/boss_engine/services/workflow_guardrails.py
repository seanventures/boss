"""THE GATES A WORKFLOW BOSS DESIGNED OR FORKED CAN NEVER DROP (BOSSAPP-1571, T8;
docs/design/DYNAMIC_WORKFLOW_DESIGN.md §3.2).

A workflow BOSS drafts for a brief — a fork of a standard with steps added, or one a design
meeting agreed — carries a marker (`MARKER`, kept in the spec so it travels with the definition
into the library and onto every later edit). `mandatory_gate_problems(spec)` is the ONE check of
what such a workflow must keep, and it runs inside `workflows.spec_problems`, the collector the
editor's Check and `publish_version` both read, and again at `start_run`. No path skips it, and
all three say the same words.

The rules, each a problem when broken:

  code         Code changes only through build steps (build, retry_build, security_fix), each of
               which runs review and the tests. No other step may write to the repository.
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

A spec with no marker (a standard, a workflow a person wrote) is not judged here: this is the
floor for what BOSS writes by itself, not a new rule for people's own workflows.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Optional

#: The spec key that marks a workflow BOSS designed or forked. Part of the spec on purpose: it
#: travels into the library with the definition and onto every edit a person makes later.
MARKER = "designed_by_boss"
ORIGINS = ("designed", "forked")

#: The only steps that may change code: each runs review and the tests (quality_bar's floor).
BUILD_CAPABILITIES = frozenset({"build", "retry_build", "security_fix"})
#: Built-in steps that write to the repository WITHOUT a build (no review, no tests).
CODE_WRITING_OUTSIDE_BUILD = frozenset({"fix_pr"})
#: MCP servers whose tools write to a repository. An agent step scoped to one would change code
#: outside a build.
REPO_WRITING_MCP = frozenset({"github", "gitlab", "bitbucket", "git"})
#: Steps that put work in front of people or production. Each one is a person's decision.
RELEASE_CAPABILITIES = frozenset({"deploy", "config_deploy", "promote_config", "social_publish"})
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
        out.append({"id": str(step["id"]), "kind": str(step.get("kind") or "capability"),
                    "capability": cap or None,
                    "approval_mode": str(approval.get("mode") or "").lower() or None,
                    "approver_role": str(approval.get("approver_role") or "") or None,
                    "follows_policy": bool(approval.get("follows_policy"))})
    return out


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


def mandatory_gate_problems(spec: Any, *, project_bar: Any = None) -> list[dict[str, Any]]:
    """Every mandatory gate a BOSS-designed or forked spec breaks, one problem each, in the
    words every door shows (Check, publish, start). [] for a spec BOSS did not draft."""
    marker = marker_of(spec)
    if marker is None:
        return []
    steps = _steps(spec)
    by_id = {str(s["id"]): s for s in steps}
    reach = _reach(steps)
    out: list[dict[str, Any]] = []

    # code: only build steps write code, and each of them runs review and the tests.
    for step in steps:
        cap = _cap(step)
        _skills, mcp = _agent_scope(step)
        writes = cap in CODE_WRITING_OUTSIDE_BUILD or any(m in REPO_WRITING_MCP for m in mcp)
        if writes:
            out.append(_problem(step["id"], "binding",
                                f"step '{step['id']}' changes code outside a build step, so it "
                                "would skip review and tests."))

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
        base = str(marker.get("base") or "its standard")
        for gate in marker.get("base_gates") or []:
            if not isinstance(gate, Mapping) or not gate.get("id"):
                continue
            gid = str(gate["id"])
            now = by_id.get(gid)
            name = f"the {gid} gate"
            if now is None:
                out.append(_problem(None, "steps", f"The fork removes {name} from {base}."))
                continue
            approval = _approval(now)
            removed = (
                (gate.get("kind") == "decision" and now.get("kind") != "decision")
                or (gate.get("capability") and _cap(now) != gate.get("capability"))
                or (gate.get("approver_role")
                    and str(approval.get("approver_role") or "") != gate["approver_role"])
                or (gate.get("approval_mode") != "auto"
                    and str(approval.get("mode") or "").lower() == "auto")
                or (not gate.get("follows_policy") and approval.get("follows_policy")))
            if removed:
                out.append(_problem(gid, "approval", f"step '{gid}': the fork removes {name} "
                                                     f"from {base}."))
    return out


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
