"""Delegation grants: the revocable answer to "may this agent act for me, and how far?". Owned by S3.

IDENTITY.md §7.3, §7.4. A grant is a row in identity_delegation_grants (+ its permission rows):
  - standing ("for 30 days", max 90, "until revoked" only when policy allows it),
  - task-bound ("for this build only": `task_run_id`, ended with the run by `end_task_grants`),
  - schedule-bound (a standing grant a schedule names; the schedule pauses when it ends).

At creation: permissions ⊆ the person's LIVE permissions at every named project ∩ every named
agent's ceiling, all delegable; the GitHub resources pass the user-repo-access guard on
multi-person installs (D28). At every use (tokens.py) the same intersection is recomputed live,
so demoting the person, lowering a ceiling or suspending an agent narrows every run at its next
call. Only a person in a human session creates a grant (`delegation:grant` is never delegable).
"""
from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional

from . import catalogue
from .delegation import (
    GRANT_DEFAULT_DAYS,
    GRANT_MAX_DAYS,
    HARD_MAX_DEPTH,
    DelegationGrant,
    GrantRequest,
    GrantStatus,
)
from .principal import AuthContext, Principal, PrincipalKind, PrincipalStatus

TASK_GRANT_MAX = timedelta(days=7)
PENDING_PREFIX = "pending:"
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
#: The GitHub App permission names a grant may carry, and their levels (read < write).
GITHUB_PERMISSIONS = frozenset({"contents", "pull_requests", "issues", "metadata", "workflows",
                                "checks", "statuses", "actions"})
LEVELS = {"none": 0, "read": 1, "write": 2}


class GrantRefused(Exception):
    def __init__(self, code: str, status: int = 403, detail: Optional[Mapping[str, Any]] = None):
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = dict(detail or {})


def _now() -> datetime:
    return datetime.now(timezone.utc)


def policy_for(org_id: str, *, db: Any):
    """S5's policy, or the frozen defaults while S5's store is not built (the defaults ARE the
    documented policy; nothing here widens on a missing store)."""
    from . import policy

    try:
        return policy.get_policy(org_id, db=db)
    except NotImplementedError:
        return policy.IdentityPolicy()


def org_max_depth(org_id: str, *, db: Any) -> int:
    return max(0, min(int(policy_for(org_id, db=db).org_max_depth), HARD_MAX_DEPTH))


def principal(db: Any, principal_id: str) -> Optional[Principal]:
    from sqlalchemy import text

    row = db.execute(text("SELECT id, kind, org_id, status, display_name, network_bound FROM identity_principals "
                          "WHERE id = :id"), {"id": principal_id}).mappings().first()
    if row is None:
        return None
    return Principal(row["id"], PrincipalKind(row["kind"]), row["org_id"], PrincipalStatus(row["status"]),
                     row["display_name"], network_bound=row["network_bound"])


def person_live(db: Any, person: Principal, project_id: Optional[str]) -> frozenset[str]:
    """The person's permissions RIGHT NOW at the project (S2's effective_permissions, which is
    cached per epoch and invalidated by every role change)."""
    from . import authz
    from .scope import ResolvedScope

    scope = (ResolvedScope.in_project(person.org_id, project_id) if project_id
             else ResolvedScope.org_level(person.org_id))
    return frozenset(authz.effective_permissions(person, scope, db=db).permissions)


# ---- read --------------------------------------------------------------------------------------------

def _from_row(db: Any, row: Mapping[str, Any]) -> DelegationGrant:
    return _from_rows(db, [row])[0]


#: identity_delegation_grants.authority_kind of the project's Captain authority (captain_authority.py).
CAPTAIN_AUTHORITY = "captain"


def is_captain_authority(grant: Optional[DelegationGrant]) -> bool:
    """The project's Captain authority: BOSS's own standing authority for always-on builds, never a
    person's consent. No person-facing path (consent, a schedule, find_covering) ever picks it."""
    return grant is not None and grant.authority_kind == CAPTAIN_AUTHORITY


#: identity_delegation_grants.authority_kind of a person's fixer authority (fix_authority.py).
FIXER_AUTHORITY = "fixer"


def is_boss_kept_authority(grant: Optional[DelegationGrant]) -> bool:
    """An authority BOSS keeps for its own agents (the Captain's, a person's fixer authority):
    never a person's consent for NEW work, so consent, schedules and find_covering skip it."""
    return grant is not None and grant.authority_kind in (CAPTAIN_AUTHORITY, FIXER_AUTHORITY)


def load(grant_id: Optional[str], *, db: Any) -> Optional[DelegationGrant]:
    from sqlalchemy import text

    if not grant_id:
        return None
    row = db.execute(text("SELECT * FROM identity_delegation_grants WHERE id = :id"), {"id": grant_id}).mappings().first()
    return _from_row(db, row) if row else None


def for_person(person_id: str, *, db: Any) -> list[DelegationGrant]:
    from sqlalchemy import text

    rows = db.execute(text("SELECT * FROM identity_delegation_grants WHERE user_principal_id = :u "
                           "ORDER BY created_at DESC"), {"u": person_id}).mappings().all()
    return _from_rows(db, rows)


def load_many(grant_ids: list[str], *, db: Any) -> list[DelegationGrant]:
    """`load` for a list, in the order given: two statements whatever the count (BOSSAPP-1538)."""
    from sqlalchemy import text

    if not grant_ids:
        return []
    rows = db.execute(text("SELECT * FROM identity_delegation_grants WHERE id = ANY(:i)"),
                      {"i": list(grant_ids)}).mappings().all()
    by_id = {r["id"]: r for r in rows}
    return _from_rows(db, [by_id[i] for i in grant_ids if i in by_id])


def _from_rows(db: Any, rows: list[Mapping[str, Any]]) -> list[DelegationGrant]:
    """_from_row for many rows: their permissions in one statement, not one per grant."""
    from sqlalchemy import text

    if not rows:
        return []
    perms: dict[str, set[str]] = {r["id"]: set() for r in rows}
    for g, k in db.execute(text("SELECT grant_id, permission_key FROM identity_delegation_grant_permissions "
                                "WHERE grant_id = ANY(:i)"), {"i": list(perms)}).all():
        perms[g].add(k)
    return [DelegationGrant(
        id=row["id"], org_id=row["org_id"], user_principal_id=row["user_principal_id"],
        agent_ids=tuple(row["agent_ids"] or ()), permissions=frozenset(perms[row["id"]]),
        project_ids=tuple(row["project_ids"] or ()), resources=row["resources"] or {},
        allow_subdelegation=row["allow_subdelegation"], allowed_children=tuple(row["allowed_children"] or ()),
        max_depth=row["max_depth"], status=GrantStatus(row["status"]), created_at=row["created_at"],
        expires_at=row["expires_at"], task_run_id=row["task_run_id"], parent_grant_id=row["parent_grant_id"],
        purpose=row["purpose"] or "", authority_kind=row.get("authority_kind")) for row in rows]


def is_live(grant: Optional[DelegationGrant], *, now: Optional[datetime] = None) -> bool:
    if grant is None or grant.status != GrantStatus.ACTIVE:
        return False
    return grant.expires_at is None or grant.expires_at > (now or _now())


def usable(grant: Optional[DelegationGrant], *, db: Any) -> bool:
    """Live, and — for a person's FIXER authority (fix_authority.py) — its org default still on
    for its project, read AT EVERY USE: turning `agents_fix_failures` off stops work already
    standing on a fixer grant (a token mint, a run's authority, a carried retry), not only new
    grants. Every place that decides whether a grant may still act asks this."""
    if not is_live(grant):
        return False
    if grant.authority_kind == FIXER_AUTHORITY:
        from . import fix_authority

        project = grant.project_ids[0] if grant.project_ids else None
        return fix_authority.enabled(db, project, org_id=grant.org_id)
    return True


def allows_as_user(grant_id: Optional[str], provider: str, *, db: Any) -> bool:
    """True only when the grant says "act as me on <provider>" explicitly."""
    grant = load(grant_id, db=db)
    if not is_live(grant):
        return False
    res = (grant.resources or {}).get(provider) or {}
    return bool(isinstance(res, Mapping) and res.get("as_user") is True)


def run_matches(grant: DelegationGrant, run_id: str) -> bool:
    """A task-bound grant covers its run and that run's children (`<run>/<child>`) only."""
    if not grant.task_run_id:
        return True
    return run_id == grant.task_run_id or run_id.startswith(grant.task_run_id + "/")


def names_agent(grant: DelegationGrant, agent_id: str) -> bool:
    return agent_id in grant.agent_ids


def child_allowed(grant: DelegationGrant, child_agent_id: str, child_role_key: str) -> bool:
    return grant.allow_subdelegation and (child_agent_id in grant.allowed_children
                                          or child_role_key in grant.allowed_children)


def github_resources(grant: Optional[DelegationGrant]) -> Mapping[str, Any]:
    if grant is None:
        return {}
    res = (grant.resources or {}).get("github") or {}
    return res if isinstance(res, Mapping) else {}


def local_resources(grant: Optional[DelegationGrant]) -> Mapping[str, Any]:
    """`resources.local` (BOSSAPP-1163): the repositories BOSS keeps ON THIS MACHINE
    (`local_<project>/<name>`, services/local_repo.py) the grant lets its agents work in. Not
    GitHub access — nothing outside the install is reached — but the same canonical name a build's
    `owner/repo` carries, so a grant minted for a project with local code covers its builds."""
    if grant is None:
        return {}
    res = (grant.resources or {}).get("local") or {}
    return res if isinstance(res, Mapping) else {}


def is_local_repo(full_name: Any) -> bool:
    from ..services.local_repo import is_local

    return is_local(full_name)


def split_repos(repos: Iterable[str]) -> tuple[list[str], list[str]]:
    """(GitHub repositories, local repositories) — the two resource blocks a grant carries."""
    github, local = [], []
    for r in repos:
        (local if is_local_repo(r) else github).append(r)
    return github, local


def grant_repos(grant: Optional[DelegationGrant]) -> frozenset[str]:
    """Every repository the grant names, GitHub and local, lower-cased (GitHub names are
    case-insensitive; a local name is written once by BOSS)."""
    return frozenset(str(r).lower() for block in (github_resources(grant), local_resources(grant))
                     for r in (block.get("repos") or ()))


# ---- create ------------------------------------------------------------------------------------------

def local_repo_registered(db: Any, project_id: str, full_name: str) -> bool:
    """Is `full_name` a repository on this machine registered (an active local binding) to the
    project? No bindings table, no registration."""
    from sqlalchemy import text

    if db is None or not db.execute(text("SELECT to_regclass('github_repository_bindings') IS NOT NULL")).scalar():
        return False
    return bool(db.execute(text(
        "SELECT 1 FROM github_repository_bindings WHERE project_id = :p AND host = 'local' "
        "AND COALESCE(status, 'active') = 'active' AND lower(full_name) = lower(:f) LIMIT 1"),
        {"p": project_id, "f": full_name}).first())


def _validate_local(resources: Mapping[str, Any], project_ids: Iterable[str] = (), *,
                    db: Any = None) -> dict[str, Any]:
    """`resources.local`: only repositories ON THIS MACHINE, each belonging to one of the grant's
    own projects (`local_<project>/…`, local_repo.project_of) AND registered there — a grant for
    project A never names project B's code, whatever a request or a workflow's input says."""
    loc = resources.get("local")
    if loc is None:
        return {}
    if not isinstance(loc, Mapping):
        raise GrantRefused("bad_resources", 422)
    repos = loc.get("repos") or []
    if not isinstance(repos, list) or not all(isinstance(r, str) and REPO_PATTERN.match(r) and is_local_repo(r)
                                              for r in repos):
        raise GrantRefused("bad_repos", 422, {"resource": "local"})
    from ..services.local_repo import project_of

    projects = set(project_ids)
    for repo in repos:
        project = project_of(repo.split("/", 1)[0])
        if project not in projects:
            raise GrantRefused("repo_outside_projects", 403, {"repo": repo, "project": project})
        if not local_repo_registered(db, project, repo):
            raise GrantRefused("repo_not_registered", 403, {"repo": repo, "project": project})
    return {"repos": sorted(set(repos))}


def _validate_github(resources: Mapping[str, Any]) -> dict[str, Any]:
    gh = resources.get("github")
    if gh is None:
        return {}
    if not isinstance(gh, Mapping):
        raise GrantRefused("bad_resources", 422)
    repos = gh.get("repos") or []
    if not isinstance(repos, list) or not all(isinstance(r, str) and REPO_PATTERN.match(r) for r in repos):
        raise GrantRefused("bad_repos", 422)
    if any(is_local_repo(r) for r in repos):
        # A repository on this machine is granted as `local`, with its project checked
        # (_validate_local) — never smuggled in as GitHub access.
        raise GrantRefused("bad_repos", 422, {"resource": "github", "reason": "local_repo_in_github"})
    out: dict[str, Any] = {"repos": sorted(set(repos))}
    for key, value in gh.items():
        if key in ("repos",):
            continue
        if key == "as_user":
            out["as_user"] = value is True
            continue
        if key not in GITHUB_PERMISSIONS or value not in LEVELS:
            raise GrantRefused("bad_github_permission", 422, {"key": key})
        out[key] = value
    return out


def multi_person_install(org_id: str, *, db: Any) -> bool:
    """D28: more than one ACTIVE human principal (the network-bridge and legacy principals do not
    count). On a one-person install the guard is off: the only person cannot be confused-deputied."""
    from sqlalchemy import text

    n = db.execute(text(
        "SELECT count(*) FROM identity_principals WHERE org_id = :o AND kind = 'user' AND status = 'active' "
        "AND NOT network_bound AND id NOT IN ('usr_legacy_shared','usr_network_operator')"), {"o": org_id}).scalar_one()
    return n > 1


def repo_guard_active(org_id: str, *, db: Any) -> bool:
    setting = policy_for(org_id, db=db).github_require_user_repo_access
    return multi_person_install(org_id, db=db) if setting is None else bool(setting)


_GUARD_CACHE_MAX = 2_048
_GUARD_CACHE: "OrderedDict[tuple[str, str, str, str], tuple[bool, float]]" = OrderedDict()
_GUARD_LOCK = threading.Lock()
GUARD_TTL_SECONDS = 15 * 60


def _github_link_version(db: Any, person_id: str) -> str:
    """Which GitHub connection of the person's an answer was about: the active linked items' ids
    and statuses. Connecting (or reconnecting, revoking) changes it, so a cached "no" from before
    the person connected their GitHub is never the answer after (R2: the consent was refused with
    github_access_lacking for 15 minutes after a successful connect)."""
    from sqlalchemy import text

    try:
        rows = db.execute(text(
            "SELECT id, status FROM identity_vault_items WHERE owner_principal_id = :p "
            "AND kind = 'oauth_user' AND provider = 'github' ORDER BY id"), {"p": person_id}).all()
    except Exception:  # noqa: BLE001 — cannot tell: never reuse an answer
        return f"unknown:{time.monotonic()}"
    return ",".join(f"{r[0]}:{r[1]}" for r in rows) or "none"


def repo_access_needed(gh: Mapping[str, Any]) -> str:
    """What the guard asks GitHub for: "push" when `gh` grants any write, else "pull"."""
    needs_write = any(LEVELS.get(str(v), 0) >= 2 for k, v in gh.items() if k in GITHUB_PERMISSIONS)
    return "push" if needs_write else "pull"


#: The fix for github_access_lacking, as the consent sheet (consentRefusal) and the workflow
#: pre-check (github.own_link) both say it.
GITHUB_LINK_FIX = "Connect your GitHub in My account › Agents"


def user_repo_access_refusal(org_id: str, person_id: str, gh: Mapping[str, Any], *, db: Any,
                             use_cache: bool = True) -> Optional[dict[str, Any]]:
    """THE confused-deputy guard's answer, without raising: None when the person may grant `gh`
    (or the guard is off on this install); else {"repo", "needs", "answer"} for the first repo
    it refuses — answer False (no link, or no access) or None (GitHub did not answer). The start
    door refuses both (check_user_repo_access); the workflow pre-check asks the same question."""
    # A repository on this machine is not on GitHub: the guard has nothing to ask about it (the
    # project's Captain authority lists bound local repositories under `github` too).
    repos = [r for r in (gh.get("repos") or ()) if not is_local_repo(r)]
    if not repos or not repo_guard_active(org_id, db=db):
        return None
    from . import github_app

    need = repo_access_needed(gh)
    link = _github_link_version(db, person_id)
    for repo in repos:
        key = (person_id, repo, need, link)
        now = time.monotonic()
        with _GUARD_LOCK:
            hit = _GUARD_CACHE.get(key)
            if use_cache and hit and now - hit[1] < GUARD_TTL_SECONDS:
                _GUARD_CACHE.move_to_end(key)
                ok: Optional[bool] = hit[0]
            else:
                ok = None
        if ok is None:
            ok = github_app.user_repo_access(person_id, repo, need, db=db)
            if ok is not None:                   # "GitHub did not answer" is asked again next time
                ts = time.monotonic()
                with _GUARD_LOCK:
                    if len(_GUARD_CACHE) >= _GUARD_CACHE_MAX:
                        expired = [k for k, (_, t) in _GUARD_CACHE.items() if ts - t >= GUARD_TTL_SECONDS]
                        for k in expired:
                            _GUARD_CACHE.pop(k, None)
                        while len(_GUARD_CACHE) >= _GUARD_CACHE_MAX:
                            _GUARD_CACHE.popitem(last=False)
                    _GUARD_CACHE[key] = (ok, ts)
                    _GUARD_CACHE.move_to_end(key)
        if ok is not True:
            return {"repo": repo, "needs": need, "answer": ok}
    return None


def check_grant_repo_access(grant: Optional[DelegationGrant], org_id: str, person_id: str,
                            gh: Mapping[str, Any], *, db: Any, use_cache: bool = True) -> None:
    """The repository guard for the grant a run stands on. A person's grant: the confused-deputy
    guard (the person must reach every repository they let an agent reach). The project's Captain
    authority: its sponsor did not choose its repositories — they are exactly the ones an Owner or
    Admin bound to the project — so every one must STILL be bound to that project, read live."""
    if is_captain_authority(grant):
        from .captain_authority import require_repos_bound

        require_repos_bound(db, grant, list(gh.get("repos") or ()))
        return
    check_user_repo_access(org_id, person_id, gh, db=db, use_cache=use_cache)


def check_user_repo_access(org_id: str, person_id: str, gh: Mapping[str, Any], *, db: Any,
                           use_cache: bool = True) -> None:
    """The confused-deputy guard: on multi-person installs the person must have at least the
    granted access on GitHub, checked with THEIR linked GitHub identity. Raises GrantRefused."""
    refused = user_repo_access_refusal(org_id, person_id, gh, db=db, use_cache=use_cache)
    if refused is not None:
        raise GrantRefused("github_access_lacking", 403,
                           {"repo": refused["repo"], "needs": refused["needs"]})


def clear_guard_cache() -> None:
    with _GUARD_LOCK:
        _GUARD_CACHE.clear()


#: Where a person reads and changes one agent's Passport (its ceiling) in the console.
PASSPORT_PATH = "/identity/agents/{agent_id}"


def ceiling_detail(db: Any, agent_ids: Iterable[str], unusable: Iterable[str]) -> dict[str, Any]:
    """`exceeds_ceiling`'s detail (v1.5.3): WHICH agents' Passports lack WHAT, each named, with
    the link to its Passport — never a bare "no agent may ever hold it"."""
    from sqlalchemy import text

    from . import passports

    perms = sorted(set(unusable))
    agents: list[dict[str, Any]] = []
    for agent_id in agent_ids:
        p = passports.get(agent_id, db=db)
        missing = sorted(set(perms) - set(p.ceiling if p is not None else ()))
        if not missing:
            continue
        name = db.execute(text("SELECT display_name FROM identity_principals WHERE id = :i"),
                          {"i": agent_id}).scalar() or agent_id
        agents.append({"id": agent_id, "name": str(name), "missing": missing,
                       "passport": PASSPORT_PATH.format(agent_id=agent_id)})
    first = agents[0] if agents else {}
    return {"permissions": perms, "agents": agents,
            "agent": ", ".join(a["name"] for a in agents) or ",".join(agent_ids),
            "agent_id": first.get("id"), "passport": first.get("passport")}


def create_grant(ctx: AuthContext, request: GrantRequest, *, db: Any) -> DelegationGrant:
    from sqlalchemy import text

    from . import authz, lineage, passports
    from .ids import new_id
    from .scope import ResolvedScope

    # Who: a person, in a human session. An agent's token never creates or widens a grant.
    if ctx is None or not ctx.is_human_session:
        raise GrantRefused("people_only", 403)
    person = ctx.principal
    decision = authz.check(ctx, "delegation:grant", ResolvedScope.org_level(person.org_id), db=db)
    if not decision.allowed:
        raise GrantRefused(decision.error_body().get("error", "forbidden"), decision.status,
                           {"permission": "delegation:grant"})
    live_person = principal(db, person.id)
    if live_person is None or not live_person.active:
        raise GrantRefused("person_inactive", 401)

    perms = frozenset(request.permissions)
    if not perms:
        raise GrantRefused("empty_permissions", 422)
    for key in perms:
        if not catalogue.is_known(key):
            raise GrantRefused("unknown_permission", 422, {"permission": key})
        if not catalogue.meta(key).delegable:
            raise GrantRefused("not_delegable", 403, {"permission": key})
    if not request.agent_ids:
        raise GrantRefused("no_agents", 422)
    if not request.project_ids:
        raise GrantRefused("no_projects", 422)
    pol = policy_for(person.org_id, db=db)
    max_depth = int(request.max_depth)
    if not 0 <= max_depth <= min(HARD_MAX_DEPTH, int(pol.org_max_depth)):
        raise GrantRefused("bad_max_depth", 422)
    if request.allowed_children and not request.allow_subdelegation:
        raise GrantRefused("children_without_subdelegation", 422)

    # Every named agent: an active Passport in this org. With ONE agent the permissions must fit
    # under its ceiling; with several (a workflow's crew) each permission must fit under at least
    # one named agent's ceiling — nothing is grantable that no named agent could ever use, and
    # every hop is still narrowed to its OWN ceiling live (tokens.live_state).
    ceilings: list[frozenset[str]] = []
    for agent_id in list(request.agent_ids) + list(request.allowed_children):
        p = passports.get(agent_id, db=db)
        if p is None and agent_id in request.allowed_children:
            continue                                   # a role key in the child allow-list
        if p is None or p.org_id != person.org_id:
            raise GrantRefused("unknown_agent", 404, {"agent": agent_id})
        if not p.active:
            raise GrantRefused("agent_inactive", 409, {"agent": agent_id})
        if agent_id in request.agent_ids:
            ceilings.append(p.ceiling)
            if len(request.agent_ids) == 1 and not perms <= p.ceiling:
                raise GrantRefused("exceeds_ceiling", 403, ceiling_detail(
                    db, [agent_id], perms - p.ceiling))
    unusable = perms - frozenset().union(*ceilings) if ceilings else perms
    if unusable:
        raise GrantRefused("exceeds_ceiling", 403, ceiling_detail(db, request.agent_ids, unusable))
    # ...and under the person's own live access at every project.
    for project_id in request.project_ids:
        missing = perms - person_live(db, live_person, project_id)
        if missing:
            raise GrantRefused("exceeds_your_access", 403, {"project": project_id,
                                                          "permissions": sorted(missing)})

    resources = dict(request.resources or {})
    gh = _validate_github(resources)
    if gh:
        resources["github"] = gh
        check_user_repo_access(person.org_id, person.id, gh, db=db)
    loc = _validate_local(resources, request.project_ids, db=db)
    if loc:
        resources["local"] = loc
    elif "local" in resources:
        del resources["local"]

    # Expiry: default 30 d, max 90 d; "until revoked" only when policy allows it.
    now = _now()
    max_days = min(int(pol.delegation_max_days), GRANT_MAX_DAYS)
    expires_at = request.expires_at
    if request.task_run_id is not None and expires_at is None:
        # "For this build only" ends with the run; an unclaimed one (consent given before the run
        # existed: `pending:`) never outlives a week.
        expires_at = now + TASK_GRANT_MAX
    if expires_at is None and not pol.delegation_allow_until_revoked:
        expires_at = now + timedelta(days=int(pol.delegation_default_days or GRANT_DEFAULT_DAYS))
    if expires_at is not None:
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= now:
            raise GrantRefused("expired", 422)
        if expires_at > now + timedelta(days=max_days):
            raise GrantRefused("too_long", 422, {"max_days": max_days})

    grant_id = new_id("dlg")
    import json

    db.execute(text(
        "INSERT INTO identity_delegation_grants (id, org_id, user_principal_id, agent_ids, project_ids, resources, "
        " allow_subdelegation, allowed_children, max_depth, task_run_id, purpose, status, expires_at) VALUES "
        "(:id, :org, :u, :agents, :projects, CAST(:res AS JSONB), :sub, :children, :depth, :task, :purpose, "
        " 'active', :exp)"),
        {"id": grant_id, "org": person.org_id, "u": person.id, "agents": list(request.agent_ids),
         "projects": list(request.project_ids), "res": json.dumps(resources), "sub": request.allow_subdelegation,
         "children": list(request.allowed_children), "depth": max_depth, "task": request.task_run_id,
         "purpose": request.purpose[:500], "exp": expires_at})
    for key in sorted(perms):
        db.execute(text("INSERT INTO identity_delegation_grant_permissions (grant_id, permission_key) "
                        "VALUES (:g, :k)"), {"g": grant_id, "k": key})
    grant = load(grant_id, db=db)
    lineage.grant_event(db, grant, "delegation.created", ctx=ctx,
                        details={"agents": list(grant.agent_ids), "permissions": sorted(perms),
                                 "projects": list(grant.project_ids), "task_run": grant.task_run_id,
                                 "expires_at": expires_at.isoformat() if expires_at else None})
    return grant


def preview_grant(ctx: AuthContext, request: GrantRequest, *, db: Any) -> dict[str, Any]:
    """POST /v1/identity/me/delegations/preview (§7.3, §10): what a create with this request would
    do, changing nothing. `ok` is exactly "create_grant would accept it" — the create runs inside a
    savepoint that is always rolled back — and the permission breakdown says why not."""
    from . import passports

    outcome: dict[str, Any] = {"ok": False, "error": None, "detail": {}}
    expires_at = None
    savepoint = db.begin_nested()
    try:
        made = create_grant(ctx, request, db=db)
        outcome["ok"] = True
        expires_at = made.expires_at
    except GrantRefused as refused:
        outcome["error"], outcome["detail"] = refused.code, dict(refused.detail)
    finally:
        savepoint.rollback()
    requested = sorted(set(request.permissions))
    not_delegable = sorted(k for k in requested if not catalogue.is_known(k) or not catalogue.meta(k).delegable)
    agents, ceilings = [], []
    for agent_id in request.agent_ids:
        p = passports.get(agent_id, db=db)
        if p is not None and p.org_id == ctx.principal.org_id:
            agents.append({"id": agent_id, "name": p.role_key.capitalize(), "active": p.active})
            ceilings.append(p.ceiling)
    union = frozenset().union(*ceilings) if ceilings else frozenset()
    over_ceiling = sorted(k for k in requested if k not in union and k not in not_delegable)
    live_person = principal(db, ctx.principal.id)
    over_access: set[str] = set()
    if live_person is not None:
        for project_id in request.project_ids:
            over_access |= set(requested) - person_live(db, live_person, project_id)
    pol = policy_for(ctx.principal.org_id, db=db)
    return {**outcome,
            "permissions": {"requested": requested,
                            "grantable": sorted(set(requested) - set(not_delegable) - set(over_ceiling)
                                                - over_access),
                            "not_delegable": not_delegable, "over_ceiling": over_ceiling,
                            "over_your_access": sorted(over_access)},
            "agents": agents, "expires_at": expires_at.isoformat() if expires_at else None,
            "max_days": min(int(pol.delegation_max_days), GRANT_MAX_DAYS)}


#: §7.3: how long before a standing grant expires its person is reminded
REMIND_BEFORE = timedelta(days=3)


def remind_expiring(*, db: Any, now: Optional[datetime] = None) -> list[str]:
    """Remind each person once, 3 days before a standing grant of theirs expires (§7.3): an email
    with SMTP, and always the `notice.grant_expiring` event (My account shows grants with their
    expiry either way). Task grants end with their run and are not reminded. Returns grant ids."""
    from sqlalchemy import text

    from . import audit
    from .authn_support import smtp_configured

    now = now or _now()
    rows = db.execute(text(
        "SELECT g.id, g.org_id, g.user_principal_id, g.expires_at, g.agent_ids, u.email, p.display_name "
        "FROM identity_delegation_grants g JOIN identity_principals p ON p.id = g.user_principal_id "
        "LEFT JOIN identity_users u ON u.principal_id = g.user_principal_id "
        "WHERE g.status = 'active' AND g.task_run_id IS NULL AND g.reminded_at IS NULL "
        "AND g.expires_at IS NOT NULL AND g.expires_at > :now AND g.expires_at <= :soon "
        "FOR UPDATE OF g SKIP LOCKED"), {"now": now, "soon": now + REMIND_BEFORE}).mappings().all()
    mail = smtp_configured()
    reminded: list[str] = []
    for r in rows:
        if mail and r["email"]:
            from . import email_signin

            email_signin.DELIVER(
                r["email"], "An agent's permission to act for you ends soon",
                f"Your delegation {r['id']} (agents: {', '.join(r['agent_ids'])}) ends on "
                f"{r['expires_at'].strftime('%Y-%m-%d %H:%M UTC')}. Work that relies on it will pause "
                "then. Extend it under My account > Agents acting for me, or let it end.")
        db.execute(text("UPDATE identity_delegation_grants SET reminded_at = :now WHERE id = :g"),
                   {"now": now, "g": r["id"]})
        audit.record(audit.SecurityEvent(
            org_id=r["org_id"], event_type="notice.grant_expiring", outcome=audit.Outcome.INFO,
            stream=audit.Stream.LINEAGE, on_behalf_of=r["user_principal_id"], grant_id=r["id"],
            target_type="delegation_grant", target_id=r["id"],
            details={"expires_at": r["expires_at"].isoformat(), "emailed": bool(mail and r["email"])}), db=db)
        reminded.append(r["id"])
    return reminded


def mark_first_use(db: Any, grant: DelegationGrant) -> None:
    from sqlalchemy import text

    from . import lineage

    # NEVER WAITS (BOSSAPP-1456): `last_used_at` is a marker, not a lock to queue on. A grant row
    # another transaction holds (a tick mid-step, a cascade) is being used or changed right now;
    # that transaction stamps it, and a token is never held up for it.
    row = db.execute(text("SELECT id, last_used_at FROM identity_delegation_grants WHERE id = :g "
                          "FOR UPDATE SKIP LOCKED"), {"g": grant.id}).first()
    if row is None:
        return
    db.execute(text("UPDATE identity_delegation_grants SET last_used_at = now() WHERE id = :g"), {"g": grant.id})
    if row[1] is None:
        lineage.grant_event(db, grant, "delegation.used_first")


def descendants(db: Any, grant_ids: Iterable[str]) -> list[str]:
    """Every child grant, transitively (parent_grant_id)."""
    from sqlalchemy import text

    rows = db.execute(text(
        "WITH RECURSIVE d(id) AS (SELECT id FROM identity_delegation_grants WHERE parent_grant_id = ANY(:ids) "
        " UNION SELECT g.id FROM identity_delegation_grants g JOIN d ON g.parent_grant_id = d.id) "
        "SELECT id FROM d"), {"ids": list(grant_ids)}).scalars().all()
    return list(rows)


def expire_due(*, db: Any, now: Optional[datetime] = None) -> list[str]:
    """Expire grants past their time, through the cascade (runs halt, tokens die)."""
    from sqlalchemy import text

    from . import cascade

    rows = db.execute(text("SELECT id, org_id FROM identity_delegation_grants WHERE status = 'active' "
                           "AND expires_at IS NOT NULL AND expires_at <= :now"), {"now": now or _now()}).all()
    for gid, org in rows:
        cascade.revoke_cascade(cascade.CascadeTrigger.GRANT_EXPIRED, gid, actor=cascade.system_actor(org),
                               reason="expired", db=db)
    return [r[0] for r in rows]


def end_task_grants(run_id: str, *, db: Any, org_id: str) -> list[str]:
    """"For this build only" ends with the build: called by the run supervisor at run end."""
    from sqlalchemy import text

    from . import cascade

    ids = db.execute(text("SELECT id FROM identity_delegation_grants WHERE task_run_id = :r AND status = 'active'"),
                     {"r": run_id}).scalars().all()
    for gid in ids:
        cascade.revoke_cascade(cascade.CascadeTrigger.GRANT_EXPIRED, gid, actor=cascade.system_actor(org_id),
                               reason="task ended", db=db)
    return list(ids)


# ---- changing a grant: extend (time only) and narrow (never wider) ----------------------------------------

def _require_live_grant(grant_id: str, db: Any) -> DelegationGrant:
    g = load(grant_id, db=db)
    if g is None:
        raise GrantRefused("not_found", 404)
    if g.status != GrantStatus.ACTIVE:
        raise GrantRefused("revoked_is_terminal", 409)
    return g


def extend_grant(ctx: AuthContext, grant_id: str, days: int, *, db: Any) -> DelegationGrant:
    """Only the person who granted it, in a human session. Extending re-authorizes, so the
    permissions are re-checked against their live access and every ceiling (no stale widening)."""
    from sqlalchemy import text

    from . import lineage, passports

    if ctx is None or not ctx.is_human_session:
        raise GrantRefused("people_only", 403)
    g = _require_live_grant(grant_id, db)
    if g.user_principal_id != ctx.principal.id or g.org_id != ctx.principal.org_id:
        raise GrantRefused("forbidden", 403, {"permission": "delegation:grant"})
    if g.task_run_id:
        raise GrantRefused("task_grants_end_with_their_run", 409)
    if is_captain_authority(g):
        # It has no end date to extend: it stands until a person revokes it.
        raise GrantRefused("captain_authority_has_no_expiry", 409)
    pol = policy_for(g.org_id, db=db)
    days = max(1, min(int(days), int(pol.delegation_max_days), GRANT_MAX_DAYS))
    person = principal(db, g.user_principal_id)
    for project_id in g.project_ids:
        missing = g.permissions - person_live(db, person, project_id)
        if missing:
            raise GrantRefused("exceeds_your_access", 403, {"project": project_id, "permissions": sorted(missing)})
    ceilings = []
    for agent_id in g.agent_ids:
        p = passports.get(agent_id, db=db)
        if p is None or not p.active:
            raise GrantRefused("agent_inactive", 409, {"agent": agent_id})
        ceilings.append(p.ceiling)
    unusable = g.permissions - frozenset().union(*ceilings)
    if unusable:
        raise GrantRefused("exceeds_ceiling", 403, ceiling_detail(db, g.agent_ids, unusable))
    new_exp = _now() + timedelta(days=days)
    db.execute(text("UPDATE identity_delegation_grants SET expires_at = :e, reminded_at = NULL WHERE id = :g"),
               {"e": new_exp, "g": g.id})
    after = load(g.id, db=db)
    lineage.grant_event(db, after, "delegation.extended", ctx=ctx, details={"change": "extended", "days": days,
                                                            "expires_at": new_exp.isoformat()})
    return after


def narrow_grant(ctx: AuthContext, grant_id: str, permissions: frozenset[str], *, db: Any) -> DelegationGrant:
    """The new set must be a strict-or-equal SUBSET (422 `narrowing_only` otherwise). The grantor or
    `delegation:revoke_any`. Every live token narrows at its next call (grants are read live)."""
    from sqlalchemy import text

    from . import authz, lineage
    from .scope import ResolvedScope

    if ctx is None or ctx.run_token is not None:
        raise GrantRefused("people_only", 403)
    g = _require_live_grant(grant_id, db)
    if g.org_id != ctx.principal.org_id:
        raise GrantRefused("not_found", 404)
    if g.user_principal_id != ctx.principal.id:
        decision = authz.check(ctx, "delegation:revoke_any", ResolvedScope.org_level(g.org_id), db=db)
        if not decision.allowed:
            raise GrantRefused("forbidden", 403, {"permission": "delegation:revoke_any"})
    asked = frozenset(permissions)
    widened = sorted(asked - g.permissions)
    if widened:
        raise GrantRefused("narrowing_only", 422, {"permission": widened[0]})
    if not asked:
        raise GrantRefused("empty_permissions", 422)
    dropped = g.permissions - asked
    if dropped:
        db.execute(text("DELETE FROM identity_delegation_grant_permissions WHERE grant_id = :g AND permission_key = ANY(:p)"),
                   {"g": g.id, "p": sorted(dropped)})
        if g.authority_kind == FIXER_AUTHORITY:
            # Remembered: BOSS never re-grants a key the person took off their fixer authority
            # (fix_authority.ensure reads `resources.fixer.withheld`).
            import json as _json

            withheld = sorted(set(((g.resources or {}).get("fixer") or {}).get("withheld") or ())
                              | set(dropped))
            db.execute(text("UPDATE identity_delegation_grants SET resources = COALESCE(resources, "
                            "'{}'::jsonb) || jsonb_build_object('fixer', CAST(:f AS jsonb)) "
                            "WHERE id = :g"), {"g": g.id, "f": _json.dumps({"withheld": withheld})})
    after = load(g.id, db=db)
    lineage.grant_event(db, after, "delegation.narrowed", ctx=ctx, details={"removed": sorted(dropped)})
    return after


# ---- just-in-time consent: does a standing or task grant cover this work? -----------------------------

def covers(g: DelegationGrant, *, agent_ids: Iterable[str], permissions: frozenset[str], project_id: Optional[str],
           repos: Iterable[str], run_id: Optional[str], db: Any) -> bool:
    """`db` is required: a lookup that names no project must be able to ask whether its agents
    span several projects (None is accepted only with a project, and then never consulted)."""
    if not is_live(g):
        return False
    agent_ids = list(agent_ids)
    if not set(agent_ids) <= set(g.agent_ids) or not permissions <= g.permissions:
        return False
    if project_id and project_id not in g.project_ids:
        return False
    if not project_id and g.project_ids and (db is None or spans_projects(db, agent_ids)):
        # One agent identity per role (BOSSAPP-1538): an identity that works in several projects is
        # never covered by a project grant from a lookup that names no project; it would match a
        # grant for any of them.
        return False
    # Every repository the work names — on GitHub or on this machine — in the grant's own blocks
    # (BOSSAPP-1163: a local build's follow-up was refused by a grant minted with no repositories).
    if {str(r).lower() for r in repos} - grant_repos(g):
        return False
    if g.task_run_id:
        if g.task_run_id.startswith(PENDING_PREFIX):
            return True                          # claimable by this person's next matching run
        return run_id is not None and run_matches(g, run_id)
    return True


def spans_projects(db: Any, agent_ids: Iterable[str]) -> bool:
    """Does any of these agents act for per-project copies merged into it (identity_agent_aliases)?"""
    from sqlalchemy import text

    ids = [a for a in agent_ids if a]
    if not ids or not db.execute(text("SELECT to_regclass('identity_agent_aliases') IS NOT NULL")).scalar():
        return False
    return db.execute(text("SELECT 1 FROM identity_agent_aliases WHERE canonical_agent_id = ANY(:a) LIMIT 1"),
                      {"a": ids}).first() is not None


def find_covering(person_id: str, *, agent_ids: Iterable[str], permissions: frozenset[str],
                  project_id: Optional[str], repos: Iterable[str], run_id: Optional[str], db: Any
                  ) -> Optional[DelegationGrant]:
    """Prefer a task grant for this very run, then a standing grant, then an unclaimed pending one
    (which is CLAIMED for `run_id` here, so it can never cover a second run)."""
    from sqlalchemy import text

    agent_ids, repos = list(agent_ids), list(repos)
    # The project's Captain authority is never a person's consent: a person's own start asks them.
    found = [g for g in for_person(person_id, db=db) if not is_boss_kept_authority(g)
             and covers(g, agent_ids=agent_ids, permissions=permissions, project_id=project_id, repos=repos, run_id=run_id,
                        db=db)]
    found.sort(key=lambda g: (0 if g.task_run_id and not g.task_run_id.startswith(PENDING_PREFIX)
                              else 1 if not g.task_run_id else 2))
    for g in found:
        if g.task_run_id and g.task_run_id.startswith(PENDING_PREFIX):
            if run_id is None:
                continue
            claimed = db.execute(text("UPDATE identity_delegation_grants SET task_run_id = :r WHERE id = :g "
                                      "AND task_run_id = :old RETURNING id"),
                                 {"r": run_id, "g": g.id, "old": g.task_run_id}).scalar()
            if not claimed:
                continue
            return load(g.id, db=db)
        return g
    return None
