"""PUBLISH TO A PERSONAL GITHUB ACCOUNT, GUIDED (first-run blocker, 2027-01).

A local project › Publish to GitHub, for a person's own account, failed twice on a first run:

  1. Create: "a GitHub App cannot create repositories in a personal account" (GitHub has no
     endpoint for it) — while the owner picker had offered "Will create as <user> (access token
     from project HelpDesk dry run)", a token of ANOTHER project (fixed in repo_creation: another
     project's token is a candidate only when explicitly shared, see `share_with_org`).
  2. After the person made the repository by hand: `github_not_reachable`, because the App was
     installed on SELECTED repositories and the new one was not among them.

`guide()` answers, for owner/repo, the one next step, so the sheet can walk the person through it
and continue on its own:

  can_create      a credential BOSS holds creates it: publish normally
  create_by_hand  none can: open GitHub's new-repository page prefilled (`new_repo_url`), then
                  "I created it, continue" (the caller asks again with created=True)
  needs_access    it exists (or the person says so) but BOSS cannot see it: `fix_url` is the App
                  installation's configure page, `instruction` the one line ("Add repo to BOSS's
                  access"); the sheet asks again when the person returns to the tab
  needs_install   the App is not installed on that account at all: `fix_url` installs it
  needs_token     no App is connected: a personal access token in Setup is the fix
  read_only       BOSS sees it but may not push
  blocked         a person switched it off in Repositories
  ready           BOSS reaches it and may push: publish into it (create=False)

STATELESS: nothing is remembered between calls. Whether the person pressed "I created it" travels
with each call (`created`), and every answer is asked of GitHub and the database afresh.

Never returns a token: the words name credentials by label only.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

log = logging.getLogger(__name__)

#: Why "All repositories" is the recommended choice for a PERSONAL account, said where the
#: person chooses (GitHub's install page offers "All repositories" / "Only select repositories";
#: an App cannot preselect it, so BOSS can only recommend it).
ALL_REPOS_TIP = ("For a personal account, choose “All repositories” when you install BOSS: every repo "
                 "you create later is reachable at once. The trade-off: BOSS's App can then read and "
                 "write every repo in that account (BOSS still only uses the repos you add to a project). "
                 "“Only select repositories” is tighter, but each new repo must be added by hand.")


def _app_on(db: Any, owner: str) -> dict[str, Any]:
    """The Setup App and its installation on `owner`: {connected, name, installed,
    installation_id, account_type, repository_selection, configure_url, install_url}."""
    from ..identity import github_setup, github_urls

    out: dict[str, Any] = {"connected": False, "name": "BOSS", "installed": False, "installation_id": None,
                           "account_type": "", "repository_selection": None, "configure_url": None,
                           "install_url": None}
    try:
        cfg = github_setup.app_config(db)
    except Exception:  # noqa: BLE001 — no identity tables on this schema
        return out
    if not cfg.get("app_id"):
        return out
    out["connected"] = True
    out["name"] = f"{cfg.get('slug') or 'BOSS'} App"
    out["install_url"] = github_urls.install_app(str(cfg.get("slug") or "")) if cfg.get("slug") else None
    rows = {str(r.get("account_login") or "").lower(): dict(r) for r in github_setup.recorded_installations(db)}
    if cfg.get("installation_id") and cfg.get("account_login"):
        rows.setdefault(str(cfg["account_login"]).lower(), {
            "installation_id": cfg["installation_id"], "account_login": cfg["account_login"],
            "account_type": cfg.get("account_type"), "repository_selection": None})
    row = rows.get(str(owner or "").lower())
    if row is None:
        return out
    out.update(installed=True, installation_id=str(row.get("installation_id") or "") or None,
               account_type=str(row.get("account_type") or ""),
               repository_selection=row.get("repository_selection"))
    out["configure_url"] = github_urls.installation_settings(
        out["installation_id"], github_urls.Account.of(owner, out["account_type"] or None))
    return out


def guide(db: Any, settings: Any, project_id: str, *, owner: str, repo: str, private: bool = True,
          created: bool = False, actor: Optional[str] = None, client: Any = None) -> dict[str, Any]:
    """The next step for publishing this project to owner/repo (see the module doc)."""
    from ..identity import github_urls
    from .local_publish import _NAME, _OWNER, check_existing
    from .repo_creation import owner_type_of, repo_creation_credential

    owner, repo = str(owner or "").strip(), str(repo or "").strip()
    full = f"{owner}/{repo}"
    out: dict[str, Any] = {"full_name": full, "state": "", "words": "", "instruction": "", "via": None,
                           "new_repo_url": None, "fix_url": None, "owner_type": None, "tip": "",
                           "created": bool(created), "tried": []}
    if not _OWNER.match(owner) or not _NAME.match(repo):
        return {**out, "state": "input", "words": "Give the GitHub owner and a repository name (letters, "
                                                  "digits, '.', '_', '-')."}
    kind = owner_type_of(db, owner, project_id=project_id, actor=actor)
    out["owner_type"] = kind or None
    personal = kind != "Organization"
    if personal:
        out["tip"] = ALL_REPOS_TIP
    if not created:
        cred = repo_creation_credential(db, settings, owner, project_id=project_id, actor=actor,
                                        owner_type=kind)
        if cred.ok:
            return {**out, "state": "can_create", "via": cred.label or None, "words": cred.words}
    # Does it already exist where BOSS can push? (created by hand, or a re-run)
    reach = check_existing(db, settings, project_id, owner=owner, name=repo, client=client, actor=actor)
    out["tried"] = [{k: t.get(k) for k in ("label", "outcome", "words")} for t in reach.get("tried") or []]
    if reach.get("ok"):
        return {**out, "state": "ready", "via": reach.get("via"),
                "words": f"BOSS reaches {full} as {reach.get('via')}. Publishing into it."}
    if reach.get("reason") == "registry_off":
        return {**out, "state": "blocked", "words": reach.get("words") or ""}
    if reach.get("reason") == "read_only":
        return {**out, "state": "read_only", "words": reach.get("words") or ""}
    if not created:
        who = "a personal GitHub account" if personal else "this account"
        return {**out, "state": "create_by_hand",
                "new_repo_url": github_urls.new_repository(owner, repo, private=private),
                "instruction": f"Create {full} on GitHub ({'private' if private else 'public'}, empty: no README), "
                               "then come back and press “I created it, continue”.",
                "words": (f"BOSS can't create repositories in {owner}: {who}, and a GitHub App cannot create "
                          "repositories in one (GitHub has no way to). Create it yourself in one click; BOSS "
                          "pushes everything into it.") if personal else
                         (f"No credential BOSS holds may create repositories in {owner}. Create it yourself in "
                          "one click; BOSS pushes everything into it.")}
    app = _app_on(db, owner)
    if app["installed"]:
        selected = app["repository_selection"] != "all"
        return {**out, "state": "needs_access", "fix_url": app["configure_url"] or app["install_url"],
                "instruction": (f"On that page, under Repository access, add {repo} to {app['name']}'s access "
                                "and press Save." if selected else
                                f"{app['name']} has access to all of {owner}'s repositories: check the name "
                                f"{full} is right, or give GitHub a moment."),
                "words": (f"{app['name']} can't see {full} yet: it is installed on {owner} for selected "
                          "repositories only. When you come back to this tab BOSS checks again, and publishes "
                          "as soon as it can." if selected else
                          f"BOSS can't see {full} yet. It checks again when you come back to this tab.")}
    if app["connected"]:
        return {**out, "state": "needs_install", "fix_url": app["install_url"],
                "instruction": f"Install {app['name']} on {owner} and give it {repo} (or All repositories).",
                "words": f"{app['name']} isn't installed on {owner}, so BOSS can't reach {full}. BOSS checks again "
                         "when you come back to this tab."}
    return {**out, "state": "needs_token",
            "instruction": f"Connect GitHub in Setup › GitHub access (the BOSS App, or a personal access token "
                           f"for {owner} that can reach {repo}).",
            "words": reach.get("words") or f"BOSS holds no GitHub credential that reaches {full}."}


# ── another project's token, shared on purpose ──────────────────────────────────────────────

class ShareRefused(RuntimeError):
    def __init__(self, message: str, status: int = 404, error: str = "not_found"):
        super().__init__(message)
        self.status, self.error = status, error

    def body(self) -> dict[str, Any]:
        return {"error": self.error, "message": str(self)}


def share_with_org(db: Any, project_id: str, connection_id: str, *, shared: bool, by: str) -> dict[str, Any]:
    """THE EXPLICIT SCOPE for another project's token: a person holding github:manage on the
    token's OWN project shares it with the organisation (every project of it may then create and
    push with it), or takes it back. Recorded as a project event and a security audit event;
    until then the token is never offered or used outside its project (repo_creation)."""
    import json

    from sqlalchemy import text

    from .core import emit_event

    row = db.execute(text(
        "SELECT c.id, c.account_login, w.org_id FROM github_connections c JOIN projects p ON p.id = c.project_id "
        "JOIN workspaces w ON w.id = p.workspace_id WHERE c.id = :c AND c.project_id = :p "
        "AND c.auth_method = 'personal_access_token'"),
        {"c": connection_id, "p": project_id}).mappings().first()
    if row is None:
        raise ShareRefused("There is no access-token connection with that id in this project.")
    db.execute(text(
        "UPDATE github_connections SET metadata = COALESCE(metadata, '{}'::jsonb) || CAST(:m AS JSONB), "
        "updated_at = now() WHERE id = :c"),
        {"m": json.dumps({"shared_with_org": "true" if shared else "false", "shared_by": by}), "c": connection_id})
    emit_event(db, project_id, "github.connection.shared_with_org" if shared else "github.connection.unshared",
               by, "github_connection", connection_id, {"shared": bool(shared)})
    try:
        from ..identity import audit

        with db.begin_nested():
            audit.record(audit.SecurityEvent(
                org_id=str(row["org_id"]), event_type="vault.connection.linked" if shared else "vault.connection.revoked",
                outcome=audit.Outcome.SUCCESS, actor_principal_id=by or None,
                actor_kind="user" if (by or "").startswith("usr_") else "system",
                target_type="github_connection", target_id=connection_id,
                details={"provider": "github", "scope": "shared_with_org", "shared": bool(shared),
                         "project_id": project_id}), db=db)
    except Exception:  # noqa: BLE001 — the project event above is the record on an older schema
        log.debug("share_with_org: the security audit event was not written", exc_info=True)
    return {"connection_id": connection_id, "shared_with_org": bool(shared),
            "words": (f"The token for {row['account_login']} may now be used by every project in the organisation."
                      if shared else f"The token for {row['account_login']} is used by this project only.")}


__all__ = ["ALL_REPOS_TIP", "ShareRefused", "guide", "share_with_org"]
