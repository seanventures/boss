"""First-run blocker (2027-01): Publish to GitHub for a PERSONAL account.

On the operator's laptop a local project › Publish to GitHub for @<user> failed twice:

  1. Create: `no_github_credential`, "a GitHub App cannot create repositories in a personal
     account" — while the owner picker had offered "Will create as <user> (access token from
     project HelpDesk dry run)", another project's token. The picker and the check disagreed.
  2. After the repo was made by hand: `github_not_reachable` — the App is installed on
     selected repositories only, and the new one was not among them.

Here: the picker and the check give ONE answer (another project's token only when shared on
purpose), and the guide walks cannot create → created by hand → no access → access granted, with
GitHub mocked (httpx.MockTransport). Synthetic accounts only.
"""
from __future__ import annotations

import types
from typing import Any

import httpx
import pytest

from boss_engine.identity import github_setup, github_urls
from boss_engine.services import local_publish, publish_guide, repo_access, repo_creation
from boss_engine.services.repo_creation import Candidate as CreateCandidate
from boss_engine.services.repo_access import Candidate as ReachCandidate

OWNER, REPO = "demo-student", "helpdesk"
SETTINGS = types.SimpleNamespace(github_token="", github_api_base_url="")
ME = "usr_demo_student"


@pytest.fixture(autouse=True)
def _fresh_probe_cache():
    repo_access.reset_probe_cache()
    yield
    repo_access.reset_probe_cache()


class _Rows:
    """A database stand-in: every SELECT answers the token-connection rows given."""

    def __init__(self, rows: list[dict[str, Any]]):
        self.rows = rows

    def execute(self, *a: Any, **k: Any) -> Any:
        rows = self.rows

        class _R:
            def mappings(self):
                return self

            def all(self):
                return rows

            def first(self):
                return None
        return _R()

    def begin_nested(self):
        raise RuntimeError("no savepoints on the stand-in")


def _other_projects_token(**over: Any) -> dict[str, Any]:
    """The laptop's case: the person's own token, kept on ANOTHER project (HelpDesk dry run)."""
    row = {"id": "ghc_dry_run", "project_id": "p_dry_run", "project_name": "HelpDesk dry run",
           "connection_label": "token", "account_login": OWNER, "api_base_url": None, "status": "active",
           "granted_permissions": ["administration", "contents", "pull_requests"], "missing_permissions": [],
           "last_test_status": "ok", "created_by": ME, "shared": False, "actor_member": True}
    return {**row, **over}


def _app_on_the_person(monkeypatch, *, selection: str = "selected") -> None:
    """The Setup App, installed on the person's own account (a User) for `selection` repos."""
    cfg = {"source": "setup", "app_id": "77", "slug": "boss-demo", "installation_id": "4242",
           "account_login": OWNER, "account_type": "User", "owner_login": OWNER, "owner_type": "User",
           "client_id": None, "html_url": None, "verified": None, "verified_at": None}
    monkeypatch.setattr(github_setup, "app_config", lambda db, org_id=None: dict(cfg))
    monkeypatch.setattr(github_setup, "recorded_installations", lambda db, org_id=None: [
        {"installation_id": "4242", "account_login": OWNER, "account_type": "User", "repository_selection": selection}])
    monkeypatch.setattr(repo_creation, "_identity_app_candidates", lambda db, owner: [CreateCandidate(
        "identity_app", "boss-demo App", "app", False, account_login=owner, account_type="User",
        words="a GitHub App cannot create repositories in a personal account",
        fix=f"Add a personal access token with the repo scope for {owner} (Setup)")])
    monkeypatch.setattr(repo_creation, "_env_app_candidates", lambda settings, owner, owner_type="": [])
    monkeypatch.setattr(repo_creation, "_install_candidates", lambda settings: [])
    from boss_engine.services.github_connections import GitHubConnectionService

    monkeypatch.setattr(GitHubConnectionService, "token_for_connection",
                        lambda self, db, *, project_id, connection_id: "ghp_synthetic_dry_run")


# ── 1. the owner picker and the check give one answer ───────────────────────────────────────

def _picker_and_check(db: Any) -> tuple[dict[str, Any], Any]:
    [picked] = [o for o in repo_creation.creating_owners(db, SETTINGS, "p_new", actor=ME) if o["login"] == OWNER]
    checked = repo_creation.repo_creation_credential(db, SETTINGS, OWNER, project_id="p_new", actor=ME)
    return picked, checked


def test_the_picker_never_offers_another_projects_token_the_check_would_refuse(monkeypatch):
    _app_on_the_person(monkeypatch)
    picked, checked = _picker_and_check(_Rows([_other_projects_token()]))
    assert picked["can_create"] is False and checked.ok is False, "the picker and the check agree: no"
    assert "HelpDesk dry run" not in str(picked["via"]) and "HelpDesk dry run" not in picked["words"]
    assert checked.reason == "no_github_credential" and "personal account" in checked.words


def test_a_token_shared_with_the_org_is_offered_and_used_alike(monkeypatch):
    _app_on_the_person(monkeypatch)
    picked, checked = _picker_and_check(_Rows([_other_projects_token(shared=True)]))
    assert picked["can_create"] is True and checked.ok is True
    assert picked["via"] == checked.label == f"{OWNER} (access token from project HelpDesk dry run)"
    assert checked.token == "ghp_synthetic_dry_run" and "ghp_synthetic" not in str(checked.as_dict())


def test_the_picker_and_the_check_read_the_same_owner_type(monkeypatch):
    """The picker passed the owner's type and the publish passed none, so an organisation's
    member-token was offered and then skipped. Both now read it from what BOSS records."""
    _app_on_the_person(monkeypatch)
    seen: list[str] = []
    real = repo_creation.candidates

    def spy(db, settings, owner, **kw):
        seen.append(kw.get("owner_type", ""))
        return real(db, settings, owner, **kw)

    monkeypatch.setattr(repo_creation, "candidates", spy)
    _picker_and_check(_Rows([]))
    assert seen == ["User", "User"]


# ── 2. the guided states, GitHub mocked ─────────────────────────────────────────────────────

def _github(reaches: set[str]) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if request.url.path == f"/repos/{OWNER}/{REPO}" and token in reaches:
            return httpx.Response(200, json={"full_name": f"{OWNER}/{REPO}", "private": True})
        return httpx.Response(404, json={"message": "Not Found"})
    return httpx.Client(transport=httpx.MockTransport(handle))


def _reach_through_the_app(monkeypatch, minted: dict[str, Any]) -> None:
    """repo_access's App candidate mints a token for owner/repo only once the repo is in the
    installation (`minted["token"]`); GitHub refuses the mint before that."""
    monkeypatch.setattr(repo_access, "_app_candidates", lambda db, o, r: [ReachCandidate(
        "app", f"the boss-demo App (its installation on {o})", mint=lambda: minted.get("token"),
        token_kind="app", api_base=github_urls.api_base())])
    monkeypatch.setattr(repo_access, "_binding_candidates", lambda *a, **k: [])
    monkeypatch.setattr(repo_access, "_connection_candidates", lambda *a, **k: [])
    monkeypatch.setattr(repo_access, "_install_candidates", lambda s: [])
    monkeypatch.setattr(local_publish, "registry_refusal", lambda c, p, f: None)


def test_cannot_create_then_created_by_hand_then_no_access_then_access_granted(monkeypatch):
    _app_on_the_person(monkeypatch, selection="selected")
    minted: dict[str, Any] = {}
    _reach_through_the_app(monkeypatch, minted)
    db = _Rows([_other_projects_token()])
    client = _github({"ghs_synthetic_app"})

    def ask(created: bool) -> dict[str, Any]:
        return publish_guide.guide(db, SETTINGS, "p_new", owner=OWNER, repo=REPO, private=True,
                                   created=created, actor=ME, client=client)

    # cannot create: GitHub's new-repository page, prefilled, private
    first = ask(False)
    assert first["state"] == "create_by_hand", first
    assert first["new_repo_url"] == f"{github_urls.web_base()}/new?owner={OWNER}&name={REPO}&visibility=private"
    assert "personal GitHub account" in first["words"] and "I created it" in first["instruction"]
    assert "All repositories" in first["tip"]
    # created by hand, the App can't see it: the installation's configure page and the one line
    blocked = ask(True)
    assert blocked["state"] == "needs_access", blocked
    assert blocked["fix_url"] == f"{github_urls.web_base()}/settings/installations/4242"
    assert f"add {REPO} to boss-demo App's access" in blocked["instruction"]
    assert "come back to this tab" in blocked["words"]
    # asked again with nothing changed: still waiting (and never a cached "cannot see")
    assert ask(True)["state"] == "needs_access"
    # access granted on GitHub: the next ask reaches it, and the sheet publishes into it
    minted["token"] = "ghs_synthetic_app"
    ready = ask(True)
    assert ready["state"] == "ready", ready
    assert "boss-demo App" in ready["via"] and "ghs_synthetic" not in str(ready)


def test_a_repo_already_reachable_is_ready_without_pressing_created(monkeypatch):
    _app_on_the_person(monkeypatch)
    _reach_through_the_app(monkeypatch, {"token": "ghs_synthetic_app"})
    got = publish_guide.guide(_Rows([]), SETTINGS, "p_new", owner=OWNER, repo=REPO, actor=ME,
                              client=_github({"ghs_synthetic_app"}))
    assert got["state"] == "ready"


def test_all_repositories_access_that_still_cannot_see_it_says_check_the_name(monkeypatch):
    _app_on_the_person(monkeypatch, selection="all")
    _reach_through_the_app(monkeypatch, {})
    got = publish_guide.guide(_Rows([]), SETTINGS, "p_new", owner=OWNER, repo=REPO, created=True, actor=ME,
                              client=_github(set()))
    assert got["state"] == "needs_access" and "check the name" in got["instruction"]


def test_a_credential_that_can_create_keeps_the_plain_publish(monkeypatch):
    _app_on_the_person(monkeypatch)
    got = publish_guide.guide(_Rows([_other_projects_token(shared=True)]), SETTINGS, "p_new", owner=OWNER,
                              repo=REPO, actor=ME)
    assert got["state"] == "can_create" and "HelpDesk dry run" in got["via"]


def test_no_app_at_all_points_to_setup(monkeypatch):
    monkeypatch.setattr(github_setup, "app_config", lambda db, org_id=None: {"source": None, "app_id": None})
    monkeypatch.setattr(github_setup, "recorded_installations", lambda db, org_id=None: [])
    _reach_through_the_app(monkeypatch, {})
    monkeypatch.setattr(repo_access, "_app_candidates", lambda db, o, r: [])
    got = publish_guide.guide(_Rows([]), SETTINGS, "p_new", owner=OWNER, repo=REPO, created=True, actor=ME,
                              client=_github(set()))
    assert got["state"] == "needs_token" and "Setup" in got["instruction"]


def test_bad_names_are_refused_in_words():
    got = publish_guide.guide(_Rows([]), SETTINGS, "p_new", owner="bad owner", repo=REPO)
    assert got["state"] == "input"


def test_the_new_repository_link_is_built_in_one_place():
    assert github_urls.new_repository("a-b", "c.d", private=False) == \
        f"{github_urls.web_base()}/new?owner=a-b&name=c.d&visibility=public"
    assert github_urls.new_repository("", "x") == f"{github_urls.web_base()}/new?name=x&visibility=private"
