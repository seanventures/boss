"""The org's repository registry (Settings › Setup › Repositories).

Every repository the GitHub App installation reaches (or, with no App, the org's token), one row
each in `github_repos`. The operator ticks the ones BOSS may use; a project then chooses only from
those. Ticking runs the three checks first — read, write, open a PR — against GitHub itself
(setup_checks.probe_repository, the same probes Setup uses): nothing says Working until all three
pass. A repository the App can only read is allowed as "Read only" (deploy config).

Unticking removes the repository from every project of the org (its bindings are disabled) and
from the next token mint (`mint_allowed`); a run already holding a token keeps it until it ends —
GitHub's one-hour expiry and the run-end revocation are the backstop.

An install that never used the registry (no rows for the org) keeps today's behaviour: nothing
here refuses anything until the registry has been refreshed once.

A repository bound through a PROJECT connection (Add a GitHub account, BOSSAPP-1015..1017) is one
no installation lists, so the lister never writes its row — and on an install whose registry is in
use, `mint_allowed` refused every mint for it (BOSSAPP-1030, found live on the third link of the
multi-account chain). The operator explicitly picking the repository IS the allow action:
creating or activating a binding registers the row (`register_binding`, source 'binding',
allowed) — unless the operator already unticked it, which still wins. `refresh` keeps those rows:
they are folded in beside what GitHub lists, and the gone-sweep never touches them (gone from the
installation says nothing about a repository the installation was never meant to list).
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from ..services.core import make_id
from .common import MultiRepoError, event, iso, jdump, jload, norm_repo, org_of_project, sql

#: The pill a registry row shows, in the order the filters count them.
STATES = ("working", "read_only", "needs_fix", "checking", "not_allowed", "archived", "unreachable")

Lister = Callable[[Any, Any, str, str], tuple[str, list[dict[str, Any]]]]
Prober = Callable[[Any, Any, str, str, str], dict[str, Any]]


# ── where the list comes from ──────────────────────────────────────────────────────────────────

def _list_from_app(db: Any) -> list[dict[str, Any]]:
    """Every account the App is installed on (BOSSAPP-945: Add a GitHub account adds
    installations beside the default one), each installation's repositories in turn. Another
    account's installation GitHub no longer lists is skipped; the default one's failure refuses,
    as before (a refresh would otherwise mark every repository gone)."""
    from ..identity import github_app, github_setup

    out: list[dict[str, Any]] = []
    default = str(github_setup.app_config(db).get("installation_id") or "")
    for inst in github_setup.installation_ids(db) or [default]:
        try:
            token = github_setup.installation_token_all(db, inst or None)
        except github_setup.GitHubSetupError:
            if not inst or inst == default:
                raise
            continue
        for page in range(1, 11):
            resp = github_app._call("GET", f"/installation/repositories?per_page=100&page={page}",  # noqa: SLF001
                                    token=token)
            if resp.status != 200:
                from ..services.failure_words import github_refusal

                raise MultiRepoError(502, "github_unreachable",
                                     github_refusal("the App's repositories", status=resp.status))
            items = (resp.json() or {}).get("repositories") or []
            out.extend(i for i in items if isinstance(i, dict))
            if len(items) < 100:
                break
    return out


def _list_from_org_token(db: Any, org_id: str) -> list[dict[str, Any]]:
    """Every repository the org's tokens were given for — all of them, one per GitHub account
    (BOSSAPP-808), not only the newest token's."""
    from ..identity import github_app, github_setup, vault

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for tok in github_setup.org_tokens(db, org_id):
        secret = vault.org_github_token(tok["id"], db=db)
        for full in tok["repos"][:200]:
            if full.lower() in seen:
                continue
            seen.add(full.lower())
            resp = github_app._call("GET", f"/repos/{full}", token=secret)  # noqa: SLF001
            if resp.status == 200 and isinstance(resp.json(), dict):
                out.append(resp.json())
            else:
                out.append({"full_name": full})
    return out


def default_lister(db: Any, settings: Any, org_id: str, project_id: str) -> tuple[str, list[dict[str, Any]]]:
    from ..identity import github_setup

    if github_setup.app_ready(db, org_id):
        return "app", _list_from_app(db)
    if github_setup.org_token(db, org_id) is not None:
        return "token", _list_from_org_token(db, org_id)
    raise MultiRepoError(409, "github_not_connected",
                         "Connect GitHub first (Setup › GitHub access): the registry lists what the "
                         "GitHub App can reach.")


# ── refresh ────────────────────────────────────────────────────────────────────────────────────

def _registry_in_use(db: Any, org_id: str) -> bool:
    return db.execute(sql("SELECT 1 FROM github_repos WHERE org_id = :o LIMIT 1"), {"o": org_id}).first() is not None


def _list_from_app_inputs(db: Any) -> tuple[str, list[str], str]:
    from ..identity import github_app, github_setup

    default = str(github_setup.app_config(db).get("installation_id") or "")
    inst_ids = github_setup.installation_ids(db) or [default]
    jwt = github_app.app_jwt(db)
    return default, inst_ids, jwt


def _fetch_list_from_app(default: str, inst_ids: list[str], jwt: str) -> list[dict[str, Any]]:
    from ..identity import github_app, github_setup

    out: list[dict[str, Any]] = []
    for inst in inst_ids:
        try:
            token = github_setup._mint_installation_token_all_with_jwt(jwt, inst or default)  # noqa: SLF001
        except github_setup.GitHubSetupError:
            if not inst or inst == default:
                raise
            continue
        for page in range(1, 11):
            resp = github_app._call("GET", f"/installation/repositories?per_page=100&page={page}",  # noqa: SLF001
                                    token=token)
            if resp.status != 200:
                from ..services.failure_words import github_refusal

                raise MultiRepoError(502, "github_unreachable",
                                     github_refusal("the App's repositories", status=resp.status))
            items = (resp.json() or {}).get("repositories") or []
            out.extend(i for i in items if isinstance(i, dict))
            if len(items) < 100:
                break
    return out


def _list_from_org_token_inputs(db: Any, org_id: str) -> list[tuple[str, list[str]]]:
    from ..identity import github_setup, vault

    return [
        (vault.org_github_token(tok["id"], db=db), list(tok["repos"][:200]))
        for tok in github_setup.org_tokens(db, org_id)
    ]


def _fetch_list_from_org_tokens(tok_secrets: list[tuple[str, list[str]]]) -> list[dict[str, Any]]:
    from ..identity import github_app

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for secret, repos in tok_secrets:
        for full in repos:
            if full.lower() in seen:
                continue
            seen.add(full.lower())
            resp = github_app._call("GET", f"/repos/{full}", token=secret)  # noqa: SLF001
            if resp.status == 200 and isinstance(resp.json(), dict):
                out.append(resp.json())
            else:
                out.append({"full_name": full})
    return out


def _apply_refresh_writes(
    db: Any,
    project_id: str,
    org_id: str,
    source: str,
    items: list[dict[str, Any]],
    *,
    first: bool,
    actor: str,
) -> dict[str, Any]:
    seen: set[str] = set()
    for item in items:
        full = str(item.get("full_name") or "").strip()
        if "/" not in full:
            continue
        key = norm_repo(full)
        if key in seen:
            continue
        seen.add(key)
        db.execute(sql(
            "INSERT INTO github_repos (id, org_id, source, github_repo_id, full_name, description, "
            "default_branch, language, private, archived, reachable, last_seen_at, pushed_at) "
            "VALUES (:id, :o, :src, :gid, :full, :desc, :branch, :lang, :priv, :arch, true, now(), "
            "CAST(:pushed AS TIMESTAMPTZ)) "
            "ON CONFLICT (org_id, lower(full_name)) DO UPDATE SET source = EXCLUDED.source, "
            "github_repo_id = COALESCE(EXCLUDED.github_repo_id, github_repos.github_repo_id), "
            "full_name = EXCLUDED.full_name, description = COALESCE(EXCLUDED.description, github_repos.description), "
            "default_branch = COALESCE(EXCLUDED.default_branch, github_repos.default_branch), "
            "language = COALESCE(EXCLUDED.language, github_repos.language), private = EXCLUDED.private, "
            "archived = EXCLUDED.archived, reachable = true, last_seen_at = now(), updated_at = now(), "
            "pushed_at = COALESCE(EXCLUDED.pushed_at, github_repos.pushed_at)"),
            {"id": make_id("ghr"), "o": org_id, "src": source,
             "gid": item.get("id") if isinstance(item.get("id"), int) else None, "full": full,
             "desc": (str(item["description"])[:300] if item.get("description") else None),
             "branch": item.get("default_branch"), "lang": item.get("language"),
             "priv": bool(item.get("private")) if item.get("private") is not None else None,
             "arch": bool(item.get("archived")),
             "pushed": str(item["pushed_at"]) if item.get("pushed_at") else None})
    # Repositories a project bound through its own connection (BOSSAPP-1030): no installation
    # lists them, so the lister above never writes their rows. They are part of what the org
    # uses — fold them in, so the first refresh grandfathers them like every used repository
    # and a later refresh never counts them gone.
    for full in _bound_full_names(db, org_id):
        if norm_repo(full) in seen:
            continue
        seen.add(norm_repo(full))
        _upsert_bound(db, org_id, full)
    # Gone from the installation: not reachable, never silently still allowed. A 'binding' row is
    # not the installation's to take away — its repository was never meant to be listed, and the
    # operator's tick stays theirs even after the binding is deactivated.
    rows = db.execute(sql("SELECT id, full_name, source FROM github_repos WHERE org_id = :o"),
                      {"o": org_id}).mappings().all()
    gone = [r["id"] for r in rows if norm_repo(r["full_name"]) not in seen and r["source"] != "binding"]
    if gone:
        db.execute(sql("UPDATE github_repos SET reachable = false, allowed = false, updated_at = now() "
                       "WHERE id = ANY(:ids)"), {"ids": gone})
    if first:
        used = _used_full_names(db, org_id)
        db.execute(sql("UPDATE github_repos SET allowed = true, allowed_by = :a, allowed_at = now() "
                       "WHERE org_id = :o AND reachable AND NOT archived AND lower(full_name) = ANY(:u)"),
                   {"o": org_id, "a": actor, "u": sorted(used)})
    event(db, project_id, "github.registry_refreshed", actor, "org", org_id,
          {"source": source, "listed": len(seen), "gone": len(gone)})
    return {"source": source, "listed": len(seen), "gone": len(gone), "first": first}


def refresh(db: Optional[Any], settings: Any, project_id: str, *, actor: str = "operator",
            lister: Optional[Lister] = None, db_engine: Any = None) -> dict[str, Any]:
    """Re-read what GitHub lists and upsert it. New rows start NOT allowed — except the first
    refresh of an org, which allows every repository a project already uses (so turning the
    registry on never takes a working repository away from anyone)."""
    if db is not None:
        org_id = org_of_project(db, project_id)
        if not org_id:
            raise MultiRepoError(404, "unknown_project", "No such project.")
        first = not _registry_in_use(db, org_id)
        source, items = (lister or default_lister)(db, settings, org_id, project_id)
        return _apply_refresh_writes(db, project_id, org_id, source, items, first=first, actor=actor)

    if db_engine is None:
        raise ValueError("refresh requires either db or db_engine")
    from ..db import begin
    from ..identity import github_setup

    with begin(db_engine) as conn:
        org_id = org_of_project(conn, project_id)
        if not org_id:
            raise MultiRepoError(404, "unknown_project", "No such project.")
        first = not _registry_in_use(conn, org_id)
        mode = ""
        app_inputs = None
        tok_secrets = None
        if lister is None:
            if github_setup.app_ready(conn, org_id):
                mode = "app"
                app_inputs = _list_from_app_inputs(conn)
            elif github_setup.org_token(conn, org_id) is not None:
                mode = "token"
                tok_secrets = _list_from_org_token_inputs(conn, org_id)
            else:
                raise MultiRepoError(
                    409, "github_not_connected",
                    "Connect GitHub first (Setup › GitHub access): the registry lists what the "
                    "GitHub App can reach.")

    if lister is not None:
        source, items = lister(None, settings, org_id, project_id)
    elif mode == "app":
        assert app_inputs is not None
        source, items = "app", _fetch_list_from_app(*app_inputs)
    else:
        assert tok_secrets is not None
        source, items = "token", _fetch_list_from_org_tokens(tok_secrets)

    with begin(db_engine) as conn:
        return _apply_refresh_writes(conn, project_id, org_id, source, items, first=first, actor=actor)


def _used_full_names(db: Any, org_id: str) -> set[str]:
    rows = db.execute(sql(
        "SELECT DISTINCT lower(b.full_name) FROM github_repository_bindings b JOIN projects p ON p.id = b.project_id "
        "JOIN workspaces w ON w.id = p.workspace_id WHERE w.org_id = :o AND b.status = 'active'"),
        {"o": org_id}).scalars().all()
    return {str(r) for r in rows}


def _bound_full_names(db: Any, org_id: str) -> list[str]:
    """The org's actively bound GitHub repositories, spelled as the bindings spell them. A
    repository BOSS keeps on this machine (`local_<project>/<name>`) is never the registry's."""
    from ..services.local_repo import is_local

    rows = db.execute(sql(
        "SELECT DISTINCT b.full_name FROM github_repository_bindings b JOIN projects p ON p.id = b.project_id "
        "JOIN workspaces w ON w.id = p.workspace_id WHERE w.org_id = :o AND b.status = 'active'"),
        {"o": org_id}).scalars().all()
    out, seen = [], set()
    for full in rows:
        name = str(full or "")
        if "/" not in name or is_local(name) or norm_repo(name) in seen:
            continue
        seen.add(norm_repo(name))
        out.append(name)
    return sorted(out, key=norm_repo)


def _upsert_bound(db: Any, org_id: str, full_name: str) -> str:
    """One row for a bound repository, deduped exactly like the lister's rows (the same conflict
    target). An existing row keeps its source and everything the operator decided; a binding is
    evidence the repository is reachable through its own connection."""
    return str(db.execute(sql(
        "INSERT INTO github_repos (id, org_id, source, full_name, reachable, last_seen_at) "
        "VALUES (:id, :o, 'binding', :full, true, now()) "
        "ON CONFLICT (org_id, lower(full_name)) DO UPDATE SET reachable = true, last_seen_at = now(), "
        "updated_at = now() RETURNING id"),
        {"id": make_id("ghr"), "o": org_id, "full": full_name}).scalar())


def register_binding(db: Any, project_id: str, full_name: str, *, actor: str = "operator",
                     connection_id: Optional[str] = None) -> Optional[str]:
    """Creating or activating a repository binding tells the registry (BOSSAPP-1030).

    The operator explicitly picking the repository IS the allow action, so an org whose registry
    is in use gets the row (source 'binding') and the allow — unless the operator already decided
    this repository (`allowed_by` set): their explicit untick still wins, binding or not. An org
    that never used the registry stays ungoverned (`mint_allowed` keeps returning None), and an
    older schema without the registry is a no-op, never a refused bind."""
    name = str(full_name or "").strip()
    from ..services.local_repo import is_local

    if "/" not in name or is_local(name):
        return None
    org_id = org_of_project(db, project_id)
    if not org_id:
        return None
    try:
        with db.begin_nested():
            if not _registry_in_use(db, org_id):
                return None
            row_id = _upsert_bound(db, org_id, name)
            db.execute(sql(
                "UPDATE github_repos SET allowed = true, allowed_by = :a, allowed_at = now(), "
                "updated_at = now() WHERE id = :i AND NOT allowed AND allowed_by IS NULL"),
                {"a": actor, "i": row_id})
    except Exception:  # noqa: BLE001 — an older schema: no registry to tell
        return None
    event(db, project_id, "github.repository_bound_registered", actor, "github_repo", row_id,
          {"repository": name, "connection_id": connection_id})
    return row_id


# ── reading ────────────────────────────────────────────────────────────────────────────────────

def state_of(row: dict[str, Any]) -> str:
    if row.get("archived"):
        return "archived"
    if not row.get("reachable", True):
        return "unreachable"
    if not row.get("allowed"):
        return "not_allowed"
    checks = jload(row.get("checks"), {}) or {}
    if not checks or not row.get("checked_at"):
        return "checking"
    read = (checks.get("read") or {}).get("ok")
    write = (checks.get("write") or {}).get("ok")
    prs = (checks.get("pull_requests") or {}).get("ok")
    if read and write and prs:
        return "working"
    if read and not write:
        return "read_only"
    return "needs_fix"


#: What Add a project says when a repository cannot join a NEW project (03-25): the same refusal
#: `project_repos._connection_for` gives, said before anything is created.
NOT_CONNECTED = ("Connect GitHub first: a new project reaches a repository through the "
                 "organisation's GitHub App (Setup › GitHub).")


def _shape(row: dict[str, Any], used_by: list[dict[str, Any]], *, app: bool = False) -> dict[str, Any]:
    checks = jload(row.get("checks"), {}) or {}
    # CAN A NEW PROJECT USE IT (03-25)? A brand-new project has no connection of its own, so it
    # reaches a repository only through the org's GitHub App (project_repos._connection_for):
    # the App is ready and lists this repository. Anything else is refused there with
    # github_not_connected — Add a project says so on the row, before it creates anything.
    attachable = bool(app and row.get("source") == "app" and row.get("reachable", True)
                      and row.get("allowed") and not row.get("archived"))
    return {
        "id": row["id"], "full_name": row["full_name"], "description": row.get("description"),
        "default_branch": row.get("default_branch") or "main", "language": row.get("language"),
        "private": row.get("private"), "archived": bool(row.get("archived")),
        "reachable": bool(row.get("reachable", True)), "allowed": bool(row.get("allowed")),
        "source": row.get("source"),
        "checks": {k: {"ok": (checks.get(k) or {}).get("ok"), "state": (checks.get(k) or {}).get("state")}
                   for k in ("read", "write", "pull_requests")},
        # Which credential the check's answer is about (its kind, never its value) and the fix.
        "credential": checks.get("credential"), "credential_label": checks.get("credential_label"),
        "hint": checks.get("hint"),
        "checked_at": iso(row.get("checked_at")), "state": state_of(row),
        "pushed_at": iso(row.get("pushed_at")),
        "used_by": used_by,
        "new_project": ({"ok": True} if attachable else
                        {"ok": False, "code": "github_not_connected", "message": NOT_CONNECTED}),
    }


_FILL_EVERY_S = 600.0


def _may_fill(db: Any, org_id: str) -> bool:
    """At most one GitHub read per org every ten minutes while it lists nothing — for the whole
    install, whichever API process serves the read (shared_state, BOSSAPP-1641)."""
    from .. import shared_state

    return shared_state.turn(f"multirepo.registry_fill:{org_id}", _FILL_EVERY_S, db=db)


def list_registry(db: Any, project_id: str, *, settings: Any = None,
                  lister: Optional[Lister] = None) -> dict[str, Any]:
    """The org's registry. FIRST READ FILLS IT (boss-1, 2026-11-05): nothing had ever pressed
    "Refresh from GitHub", so Advanced › Repositories said "reaches 0 repositories · Save · 0
    allowed" beside two working repos, and Import a repo listed nothing to import. With `settings`
    (the API's read), an org whose registry was never filled is read from GitHub once — the first
    refresh allows every repository a project already uses, so nothing working is taken away. A
    GitHub that cannot be reached leaves the empty list, as before."""
    org_id = org_of_project(db, project_id)
    if not org_id:
        raise MultiRepoError(404, "unknown_project", "No such project.")
    if settings is not None and not _registry_in_use(db, org_id) and _may_fill(db, org_id):
        try:
            with db.begin_nested():
                refresh(db, settings, project_id, actor="system", lister=lister)
        except Exception:  # noqa: BLE001 — unreachable GitHub: show what is known (nothing)
            pass
    rows = [dict(r) for r in db.execute(sql(
        "SELECT * FROM github_repos WHERE org_id = :o ORDER BY allowed DESC, archived, lower(full_name)"),
        {"o": org_id}).mappings().all()]
    users = db.execute(sql(
        "SELECT lower(b.full_name) AS f, p.id AS project_id, p.name FROM github_repository_bindings b "
        "JOIN projects p ON p.id = b.project_id JOIN workspaces w ON w.id = p.workspace_id "
        "WHERE w.org_id = :o AND b.status = 'active' ORDER BY p.name"), {"o": org_id}).mappings().all()
    by_repo: dict[str, list[dict[str, Any]]] = {}
    for u in users:
        by_repo.setdefault(u["f"], []).append({"project_id": u["project_id"], "name": u["name"]})
    from ..identity import github_setup

    try:
        app = bool(github_setup.app_ready(db, org_id))
    except Exception:  # noqa: BLE001 — no identity tables: no App
        app = False
    items = [_shape(r, by_repo.get(norm_repo(r["full_name"]), []), app=app) for r in rows]
    counts = {"all": len(items), "allowed": sum(1 for i in items if i["allowed"]),
              "needs_fix": sum(1 for i in items if i["state"] in ("needs_fix", "read_only")),
              "not_allowed": sum(1 for i in items if not i["allowed"])}
    return {"org_id": org_id, "items": items, "counts": counts, "in_use": bool(items),
            "connection": _connection_summary(db, org_id)}


def _connection_summary(db: Any, org_id: str) -> dict[str, Any]:
    from ..identity import github_setup

    try:
        cfg = github_setup.app_config(db, org_id)
        if cfg.get("source") != "setup":
            cfg = github_setup.app_config(db)
        links = github_setup.links(cfg) if cfg.get("source") == "setup" else {}
    except Exception:  # noqa: BLE001 — no identity tables: no App to describe
        cfg, links = {}, {}
    return {"kind": "app" if cfg.get("source") == "setup" else "token",
            "account_login": cfg.get("account_login"), "account_type": cfg.get("account_type"),
            "app_slug": cfg.get("slug"),
            # Where the operator changes which repositories the App reaches (github_urls).
            "change_url": links.get("installation") or links.get("install")}


def get_row(db: Any, org_id: str, repo_id: str) -> dict[str, Any]:
    row = db.execute(sql("SELECT * FROM github_repos WHERE id = :i AND org_id = :o"),
                     {"i": repo_id, "o": org_id}).mappings().first()
    if row is None:
        raise MultiRepoError(404, "unknown_repository", "No such repository in this organization's registry.")
    return dict(row)


def projects_using(db: Any, org_id: str, full_name: str) -> list[dict[str, Any]]:
    """The org's projects already bound to this repository (active bindings), by name: the
    registry's `used_by`, for one repository."""
    rows = db.execute(sql(
        "SELECT DISTINCT p.id AS project_id, p.name FROM github_repository_bindings b "
        "JOIN projects p ON p.id = b.project_id JOIN workspaces w ON w.id = p.workspace_id "
        "WHERE w.org_id = :o AND b.status = 'active' AND lower(b.full_name) = :f ORDER BY p.name"),
        {"o": org_id, "f": norm_repo(full_name)}).mappings().all()
    return [{"project_id": str(r["project_id"]), "name": str(r["name"])} for r in rows]


def by_full_name(db: Any, org_id: str, full_name: str) -> Optional[dict[str, Any]]:
    row = db.execute(sql("SELECT * FROM github_repos WHERE org_id = :o AND lower(full_name) = :f"),
                     {"o": org_id, "f": norm_repo(full_name)}).mappings().first()
    return dict(row) if row else None


# ── the checks ───────────────────────────────────────────────────────────────────────────────

#: What the repo check names a credential by (its kind, never its value).
CREDENTIAL_LABELS = {"app": "the BOSS GitHub App", "org_token": "the org access token",
                     "app_read": "the BOSS GitHub App (read only)"}


def _probe_score(found: dict[str, Any]) -> int:
    checks = found.get("checks") or {}
    return sum(1 for name in ("read", "write", "pull_requests")
               if (checks.get(name) or {}).get("ok") is True)


def default_prober(db: Any, settings: Any, org_id: str, project_id: str, full_name: str) -> dict[str, Any]:
    """Probe with every credential limited to THIS repository and report the BEST one's real
    capability, naming its kind (`credential`): the App's installation token when it is installed
    on the owner, the org token given for the repository, and last a read-only App token.

    The first credential that minted used to be the answer: on a public repository the App was
    not installed for, its token read and could not write, so the check said `cant_write` while
    the org token beside it had full write (seanventures/boss, 2026-12-23)."""
    from ..identity import github_app, github_setup
    from ..services import setup_checks

    owner, _, name = full_name.partition("/")
    best: Optional[dict[str, Any]] = None
    skip: list[str] = []
    tried: list[str] = []
    while True:
        try:
            found_cred = github_setup.control_plane_credential(db, owner, name, skip=skip)
        except Exception:  # noqa: BLE001 — this kind could not be used: the next one may
            found_cred = None
        if found_cred is None:
            break
        kind, token = found_cred
        skip.append(kind)
        tried.append(kind)
        found = setup_checks.probe_repository(token, full_name, api_base=github_app.api_base())
        found["credential"] = kind
        if best is None or _probe_score(found) > _probe_score(best):
            best = found
        if found.get("state") == "working":
            break
    if (best is None or _probe_score(best) == 0) and github_setup.app_ready(db, org_id):
        try:
            tok = github_app.mint_installation_token([full_name], {"contents": "read", "metadata": "read"}, db=db)
            github_setup._account_for(tok)  # noqa: SLF001 — revoked like every control-plane token
            found = setup_checks.probe_repository(tok.token, full_name, api_base=github_app.api_base())
            found["credential"] = "app_read"
            tried.append("app_read")
            if best is None or _probe_score(found) > _probe_score(best):
                best = found
        except Exception:  # noqa: BLE001
            pass
    if best is None:
        at = setup_checks.iso(setup_checks.now_utc())
        return {"state": "no_access", "credential": None, "credentials_tried": tried,
                "checks": {"read": {"ok": False, "state": "no_access", "at": at},
                           "write": {"ok": None, "state": "not_run", "at": None},
                           "pull_requests": {"ok": None, "state": "not_run", "at": None}}}
    best["credentials_tried"] = tried
    best["credential_label"] = CREDENTIAL_LABELS.get(str(best.get("credential")), "")
    if best.get("state") in ("cant_write", "cant_open_prs"):
        best["hint"] = (
            "No credential BOSS holds for %s can %s. Install the BOSS GitHub App on %s with "
            "Contents and Pull requests set to Read and write, or add an access token for %s "
            "with those permissions." % (full_name, "write to it" if best["state"] == "cant_write"
                                         else "open pull requests there", owner, full_name))
    return best


def check(db: Any, settings: Any, project_id: str, repo_id: str, *, actor: str = "operator",
          prober: Optional[Prober] = None) -> dict[str, Any]:
    org_id = org_of_project(db, project_id) or ""
    row = get_row(db, org_id, repo_id)
    found = (prober or default_prober)(db, settings, org_id, project_id, row["full_name"])
    checks = {**(found.get("checks") or {}), "state": found.get("state")}
    for extra in ("credential", "credential_label", "hint"):
        if found.get(extra):
            checks[extra] = found[extra]
    db.execute(sql("UPDATE github_repos SET checks = CAST(:c AS JSONB), checked_at = now(), "
                   "default_branch = COALESCE(:b, default_branch), updated_at = now() WHERE id = :i"),
               {"c": jdump(checks), "b": found.get("default_branch"), "i": repo_id})
    event(db, project_id, "github.registry_checked", actor, "github_repo", repo_id,
          {"repository": row["full_name"], "state": found.get("state")})
    return _shape(get_row(db, org_id, repo_id), [])


def set_allowed(db: Any, settings: Any, project_id: str, repo_id: str, allowed: bool, *,
                actor: str = "operator", prober: Optional[Prober] = None) -> dict[str, Any]:
    org_id = org_of_project(db, project_id) or ""
    row = get_row(db, org_id, repo_id)
    if allowed:
        if row.get("archived"):
            raise MultiRepoError(409, "archived", f"{row['full_name']} is archived on GitHub; it cannot be allowed.")
        if not row.get("reachable", True):
            raise MultiRepoError(409, "unreachable",
                                 f"The GitHub App no longer reaches {row['full_name']}. Add it in GitHub first.")
        db.execute(sql("UPDATE github_repos SET allowed = true, allowed_by = :a, allowed_at = now(), "
                       "updated_at = now() WHERE id = :i"), {"a": actor, "i": repo_id})
        shaped = check(db, settings, project_id, repo_id, actor=actor, prober=prober)
        event(db, project_id, "github.repository_allowed", actor, "github_repo", repo_id,
              {"repository": row["full_name"], "state": shaped["state"]})
        return shaped
    db.execute(sql("UPDATE github_repos SET allowed = false, allowed_by = :a, allowed_at = now(), "
                   "updated_at = now() WHERE id = :i"), {"a": actor, "i": repo_id})
    removed = _remove_everywhere(db, org_id, row["full_name"], actor)
    event(db, project_id, "github.repository_disallowed", actor, "github_repo", repo_id,
          {"repository": row["full_name"], "removed_from_projects": removed})
    return _shape(get_row(db, org_id, repo_id), [])


def allow(db: Any, settings: Any, project_id: str, repo_id: str, allowed: bool, *, actor: str = "operator",
          auth: Any = None, prober: Optional[Prober] = None) -> dict[str, Any]:
    """Tick / untick one repository for BOSS, with its security audit event. The console's PATCH
    /v1/github/repos/{id} and the agent's allow_repository both come here."""
    row = set_allowed(db, settings, project_id, repo_id, allowed, actor=actor, prober=prober)
    if auth is not None:
        from ..identity import audit

        audit.record(audit.SecurityEvent.from_context(
            auth, "repository.allowed" if allowed else "repository.disallowed", audit.Outcome.SUCCESS,
            target_type="github_repo", target_id=repo_id, permission="repository:register",
            scope=f"project:{project_id}", details={"repository": row["full_name"], "state": row["state"]}),
            db=db)
    return row


def _remove_everywhere(db: Any, org_id: str, full_name: str, actor: str) -> list[str]:
    """Unticked: out of every project (bindings disabled; a default moves to the next repo)."""
    from ..services import setup_actions

    rows = db.execute(sql(
        "SELECT b.id, b.project_id FROM github_repository_bindings b JOIN projects p ON p.id = b.project_id "
        "JOIN workspaces w ON w.id = p.workspace_id WHERE w.org_id = :o AND lower(b.full_name) = :f "
        "AND b.status = 'active'"), {"o": org_id, "f": norm_repo(full_name)}).mappings().all()
    for r in rows:
        setup_actions.remove_repository(db, r["project_id"], r["id"], actor=actor)
    return sorted({r["project_id"] for r in rows})


def save_allowed(db: Any, settings: Any, project_id: str, allowed_ids: list[str], *, actor: str = "operator",
                 prober: Optional[Prober] = None) -> dict[str, Any]:
    """The screen's "Save · N allowed": tick exactly these, untick the rest (one transaction)."""
    org_id = org_of_project(db, project_id) or ""
    want = set(allowed_ids)
    rows = db.execute(sql("SELECT id, allowed FROM github_repos WHERE org_id = :o"), {"o": org_id}).mappings().all()
    known = {r["id"] for r in rows}
    unknown = want - known
    if unknown:
        raise MultiRepoError(404, "unknown_repository", "Some repositories are not in the registry.",
                             ids=sorted(unknown))
    for r in rows:
        if r["id"] in want and not r["allowed"]:
            set_allowed(db, settings, project_id, r["id"], True, actor=actor, prober=prober)
        elif r["id"] not in want and r["allowed"]:
            set_allowed(db, settings, project_id, r["id"], False, actor=actor, prober=prober)
    return list_registry(db, project_id)


# ── enforcement ──────────────────────────────────────────────────────────────────────────────

def may_clone(db: Any, org_id: Optional[str], full_name: str) -> Optional[bool]:
    """Whether egress will clone `full_name`. None when the registry is not in use.

    One answer with `mint_allowed`: that list is what the registry refuses, and a clone
    is allowed only when this name is not on it.
    """
    name = norm_repo(full_name)
    if not name:
        return None
    refused = mint_allowed(db, org_id, [name])
    if refused is None:
        return None
    return name not in {norm_repo(item) for item in refused}


def registration_disagreement(*, binding_status: str = "", connection_status: str = "",
                              last_test_status: str = "", may_clone: Optional[bool] = None,
                              reason: Optional[str] = None,
                              full_name: str = "") -> Optional[str]:
    """Deny reason when a registration still looks usable and the allow-list says not_allowed.

    Archived, unreachable, and an unused registry are different facts and do not use this reason.
    The sentence is the allow-list decision, not a claim that the registration is active or passed.
    """
    if may_clone is not False or reason != "not_allowed":
        return None
    if str(binding_status or "") != "active":
        return None
    test_passed = str(last_test_status or "") == "passed"
    connection_active = str(connection_status or "") == "active"
    if not test_passed and not connection_active:
        return None
    name = full_name or "this repository"
    return (f"{name}: not allowed by the org allow-list. "
            f"Egress will refuse the clone (repo_not_allowed).")


def refusal_reason(db: Any, org_id: Optional[str], full_name: str) -> Optional[str]:
    """The registry row's state (`not_allowed`, `archived`, …), or None when it has no row."""
    name = norm_repo(full_name)
    if not org_id or not name:
        return None
    try:
        with db.begin_nested():
            row = db.execute(sql(
                "SELECT allowed, archived, reachable, checks, checked_at FROM github_repos "
                "WHERE org_id = :o AND lower(full_name) = :f"),
                {"o": org_id, "f": name}).mappings().first()
    except Exception:  # noqa: BLE001 — no registry is not itself a disagreement
        return None
    if row is None:
        return None
    return state_of(dict(row))


def _looks_usable(binding_status: Any, connection_status: Any, last_test_status: Any) -> bool:
    """The registration a person would read as active or passed."""
    return (str(binding_status or "") in ("active", "passed")
            or str(connection_status or "") == "active"
            or str(last_test_status or "") == "passed")


def clone_note(db: Any, org_id: Optional[str], *, full_name: str, binding_status: Any,
               connection_status: Any, last_test_status: Any,
               registry_row: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """What egress will do, and the status a person should read for this repository.

    Stored rows stay as they are. When the allow-list says not_allowed, the view follows
    that decision (`status`, `state`, `last_test_status`) and carries `deny_reason`.
    """
    try:
        verdict = may_clone(db, org_id, full_name)
        if verdict is False and registry_row is not None:
            reason = state_of(registry_row)
        elif verdict is False:
            reason = refusal_reason(db, org_id, full_name)
        else:
            reason = None
        warning = registration_disagreement(
            binding_status=str(binding_status or ""),
            connection_status=str(connection_status or ""),
            last_test_status=str(last_test_status or ""),
            may_clone=verdict, reason=reason, full_name=full_name or "")
    except Exception:  # noqa: BLE001 — a list of repositories still loads without the note
        return {}
    note: dict[str, Any] = {}
    if verdict is not None:
        note["clone_allowed"] = verdict
    refused = (verdict is False and reason == "not_allowed"
               and _looks_usable(binding_status, connection_status, last_test_status))
    if refused:
        name = full_name or "this repository"
        note["status"] = "not_allowed"
        note["connection_status"] = "not_allowed"
        note["last_test_status"] = "not_allowed"
        note["state"] = "not_allowed"
        note["deny_reason"] = "repo_not_allowed"
        note["allow_list_warning"] = warning or (
            f"{name}: not allowed by the org allow-list. "
            f"Egress will refuse the clone (repo_not_allowed).")
    elif warning:
        note["allow_list_warning"] = warning
    return note


def mint_allowed(db: Any, org_id: Optional[str], repos: list[str]) -> Optional[list[str]]:
    """The repositories of `repos` the registry REFUSES (unticked, archived, unreachable), or None
    when the registry is not in use for this org (an install that never refreshed it).

    A repository BOSS keeps on this machine (`local_<project>/<name>`, BOSSAPP-918) is never the
    GitHub registry's to refuse: nothing is minted or cloned through egress for it."""
    from ..services.local_repo import is_local

    repos = [r for r in repos if not is_local(r)] if repos else repos
    if not org_id or not repos:
        return None if not org_id else []
    try:
        with db.begin_nested():
            if not _registry_in_use(db, org_id):
                return None
            rows = db.execute(sql("SELECT lower(full_name) AS f, allowed, archived, reachable FROM github_repos "
                                  "WHERE org_id = :o AND lower(full_name) = ANY(:r)"),
                              {"o": org_id, "r": [norm_repo(r) for r in repos]}).mappings().all()
    except Exception:  # noqa: BLE001 — an older schema: the registry does not exist yet
        return None
    ok = {r["f"] for r in rows if r["allowed"] and not r["archived"] and r["reachable"]}
    return [r for r in repos if norm_repo(r) not in ok]
