"""GitHub for agent runs: per-run, down-scoped App installation tokens; the user's own OAuth only
when the grant says "as me on GitHub"; the user-repo-access guard. Owned by S3. IDENTITY.md §7.9.

  - A run's installation token is minted with `repositories=[the run's repo(s)]` and
    `permissions = grant.github ∩ every passport.external_ceiling in the chain ∩ step needs`
    (`metadata: read` always). GitHub refusing a permission (422) is a refusal here: BOSS never
    retries with the installation's full permission set (today's adapter does; this does not).
  - The token is held in THIS process's memory (the egress proxy's), never in the vault, never in a
    sandbox, and revoked at run end and by the cascade (`DELETE /installation/token`).
  - The user's own OAuth (user-to-server, rotating refresh) is vaulted; `vault.REFRESHERS["github"]`
    and `vault.REVOKERS["github"]` are installed by `install_provider_hooks()`.
  - The guard (D28): on multi-person installs, a grant naming repos needs the PERSON to have that
    access on GitHub, checked with their own token (`GET /repos/{o}/{r}` -> permissions).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from . import github_urls, jwks
from .principal import RunTokenClaims, TaskBinding

log = logging.getLogger(__name__)

API_BASE_ENV = github_urls.API_BASE_ENV
APP_ID_ENV = "BOSS_GITHUB_APP_ID"
INSTALLATION_ENV = "BOSS_GITHUB_APP_INSTALLATION_ID"
CLIENT_ID_ENV = "BOSS_GITHUB_APP_CLIENT_ID"
CLIENT_SECRET_ENV = "BOSS_GITHUB_APP_CLIENT_SECRET"
LEVELS = {"none": 0, "read": 1, "write": 2}
NAMES = {0: "none", 1: "read", 2: "write"}


class GitHubRefused(Exception):
    def __init__(self, code: str, status: int = 403):
        super().__init__(code)
        self.code = code
        self.status = status
        #: A token GitHub minted that must not be used (the wrong repository); revoke it.
        self.stray_token: Optional[str] = None


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes = field(repr=False)

    def json(self) -> Any:
        return json.loads(self.body or b"null")


def _default_transport(method: str, url: str, headers: Mapping[str, str], body: Optional[bytes]) -> Response:
    """S1's SSRF-safe client. Until it lands, the fixed public GitHub hosts only go through httpx;
    any other host (an Enterprise base URL) is refused rather than fetched unsafely."""
    from . import http

    try:
        r = http.fetch(method, url, headers=headers, data=body, purpose="github")
        return Response(r.status, r.body)
    except NotImplementedError:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        api_host = (urlsplit(api_base()).hostname or "").lower()
        allowed_hosts = {github_urls.PUBLIC_API_HOST, github_urls.PUBLIC_WEB_HOST}
        if api_host:
            allowed_hosts.add(api_host)
        if host not in allowed_hosts or parts.scheme != "https":
            raise GitHubRefused("outbound_client_unavailable", 503)
        import ssl

        import httpx

        ca = (os.environ.get("SSL_CERT_FILE") or os.environ.get("GIT_SSL_CAINFO") or "").strip()
        verify: Any = ssl.create_default_context(cafile=ca) if ca else True
        resp = httpx.request(method, url, headers=dict(headers), content=body, timeout=10.0,
                             follow_redirects=False, verify=verify)
        return Response(resp.status_code, resp.content)


#: Replaced in tests by a recording mock. Signature: (method, url, headers, body) -> Response.
TRANSPORT: Callable[[str, str, Mapping[str, str], Optional[bytes]], Response] = _default_transport


def api_base() -> str:
    return github_urls.install_api_base()


def _call(method: str, path: str, *, token: str, scheme: str = "Bearer", body: Any = None) -> Response:
    from ..db import assert_not_in_written_tx

    assert_not_in_written_tx(f"github_app.{method}")
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "boss-identity"}
    if token:
        headers["Authorization"] = f"{scheme} {token}"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    url = path if path.startswith(("https://", "http://")) else f"{api_base()}{path}"
    # THE SEND POINT (BOSSAPP-1286): a credential goes only to the host it belongs to.
    try:
        github_urls.check_send(token, url, where="github_app")
    except github_urls.CrossHostCredential:
        raise GitHubRefused("credential_host_mismatch", 403) from None
    return TRANSPORT(method, url, headers, data)


# ---- the App ----------------------------------------------------------------------------------------

def _app_private_key_pem(db: Any) -> str:
    from sqlalchemy import text

    from . import vault

    item = db.execute(text("SELECT id FROM identity_vault_items WHERE kind = 'app_private_key' AND provider = 'github' "
                           "AND status = 'active' ORDER BY created_at DESC LIMIT 1")).scalar() if db is not None else None
    if item:
        return vault.read_secret(item, db=db, kind=vault.VaultItemKind.APP_PRIVATE_KEY)
    raise GitHubRefused("app_not_configured", 503)


def app_jwt(db: Any, *, now: Optional[int] = None) -> str:
    """RS256 App JWT (GitHub's format; BOSS's own tokens are EdDSA)."""
    from .github_setup import app_config

    app_id = app_config(db)["app_id"]
    if not app_id:
        raise GitHubRefused("app_not_configured", 503)
    key = serialization.load_pem_private_key(_app_private_key_pem(db).encode(), password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise GitHubRefused("app_key_not_rsa", 503)
    now = int(time.time()) if now is None else now
    header = {"alg": "RS256", "typ": "JWT"}
    claims = {"iat": now - 60, "exp": now + 540, "iss": str(app_id)}
    signing_input = f"{jwks.b64u(jwks.canonical(header))}.{jwks.b64u(jwks.canonical(claims))}".encode()
    sig = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    # The App's JWT belongs to the install's GitHub host (BOSSAPP-1286).
    return github_urls.tag(signing_input.decode() + "." + jwks.b64u(sig), api_base())


CONTROL_PLANE_KIND = "control_plane"


@dataclass(frozen=True)
class InstallationToken:
    token: str = field(repr=False)
    expires_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    repositories: tuple[str, ...] = ()
    permissions: Mapping[str, str] = field(default_factory=dict)
    #: "installation" (the App's, revoked at run end) | "as_me" (the person's own connection) |
    #: "connection" (the project connection the run's repos are bound to, BOSSAPP-1027) |
    #: "org_token" (the org's fine-grained token) | "control_plane" (the worker's own App token for
    #: this run's PR, github_setup). Only App tokens (installation, control_plane) are revoked at GitHub.
    kind: str = "installation"

    def __post_init__(self) -> None:
        # Every GitHub credential BOSS mints or holds is GitHub's alone (rc6 N-1, env_refs).
        from ..services.env_refs import provider_binding, register_host_credential

        register_host_credential(self.token, provider_binding("github"), f"A GitHub {self.kind} token")


@dataclass(frozen=True)
class PreparedMint:
    """Everything a mint reads from the database, so the request to GitHub can be sent after
    the connection that read it is given back (no network call while holding one)."""
    installation_id: str
    jwt: str = field(repr=False)
    body: Mapping[str, Any] = field(default_factory=dict)
    repos: tuple[str, ...] = ()
    permissions: Mapping[str, str] = field(default_factory=dict)


def mint_installation_token(repos: list[str], permissions: Mapping[str, str], *, db: Any) -> InstallationToken:
    return mint_prepared(prepare_installation_token(repos, permissions, db=db))


def prepare_installation_token(repos: list[str], permissions: Mapping[str, str], *,
                               db: Any) -> PreparedMint:
    """The database half of a mint: the installation, the App's JWT and the request body."""
    from .github_setup import app_config, installation_for_owner

    cfg = app_config(db)
    inst = cfg["installation_id"]
    if not inst:
        raise GitHubRefused("app_not_installed", 503)
    if not repos:
        raise GitHubRefused("no_repo", 403)
    owners = {r.split("/", 1)[0] for r in repos}
    if len(owners) != 1:
        raise GitHubRefused("one_owner_per_token", 403)
    # ONE APP, SEVERAL ACCOUNTS (BOSSAPP-945): a repository's token comes from the installation on
    # the account that owns it; the default installation when BOSS knows no other for that owner.
    if cfg.get("source") == "setup":
        inst = installation_for_owner(db, next(iter(owners))) or inst
    body = {"repositories": [r.split("/", 1)[1] for r in repos], "permissions": dict(permissions)}
    return PreparedMint(installation_id=str(inst), jwt=app_jwt(db), body=body,
                        repos=tuple(repos), permissions=dict(permissions))


def mint_prepared(prepared: PreparedMint) -> InstallationToken:
    """The network half of a mint: one POST to GitHub, no database."""
    repos, permissions = list(prepared.repos), prepared.permissions
    resp = _call("POST", f"/app/installations/{prepared.installation_id}/access_tokens",
                 token=prepared.jwt, body=dict(prepared.body))
    if resp.status != 201 and resp.status != 200:
        # 422 "permissions requested are not granted": refuse. Never widen to the installation's set.
        raise GitHubRefused(f"mint_failed_{resp.status}", 502 if resp.status >= 500 else 403)
    data = resp.json()
    # THE TOKEN MUST BE FOR THE REPOSITORY ASKED FOR. The request names repositories without
    # their owner; an installation on another account answers for ITS same-named repository
    # (paramg/boss for seanventures/boss) — a token that reads a public repository and can write
    # nothing there. GitHub lists what it minted for: anything else is a refusal.
    listed = data.get("repositories") if isinstance(data, dict) else None
    if isinstance(listed, list) and listed and all(isinstance(r, dict) and r.get("full_name") for r in listed):
        got = {str(r["full_name"]).lower() for r in listed}
        if not {str(r).lower() for r in repos} <= got:
            refused = GitHubRefused("repository_not_in_installation", 403)
            # Never revoked here (the caller may hold a transaction): handed back, so the
            # caller registers it with the sweep like every other control-plane token.
            refused.stray_token = (github_urls.tag(str(data["token"]), api_base())
                                   if data.get("token") else None)
            raise refused
    exp = datetime.fromisoformat(str(data.get("expires_at", "")).replace("Z", "+00:00")) \
        if data.get("expires_at") else datetime.now(timezone.utc) + timedelta(hours=1)
    # The App's token belongs to the App's GitHub (the install's API base, BOSSAPP-1286).
    return InstallationToken(token=github_urls.tag(str(data["token"]), api_base()), expires_at=exp,
                             repositories=tuple(repos), permissions=dict(permissions))


def revoke_installation_token(token: str) -> bool:
    try:
        resp = _call("DELETE", "/installation/token", token=token)
    except Exception:  # noqa: BLE001
        log.warning("installation token revocation failed (network)")
        return False
    return resp.status in (204, 401)    # 401: already dead


# ---- what a run may do on GitHub --------------------------------------------------------------------

def run_repos(task: TaskBinding) -> list[str]:
    repos = (task.resources or {}).get("github") or []
    return [r for r in repos if isinstance(r, str)]


#: What a run with no declared GitHub needs may do: read.
DEFAULT_NEEDS: Mapping[str, str] = {"contents": "read", "pull_requests": "read", "issues": "read",
                                    "checks": "read", "statuses": "read", "actions": "read"}


def run_permissions(claims: RunTokenClaims, *, db: Any) -> dict[str, str]:
    """grant.github ∩ external_ceiling(every agent in the chain) ∩ step needs. Min level per key."""
    from . import grants, passports

    grant = grants.load(claims.grant_id, db=db)
    sources: list[Mapping[str, Any]] = []
    if grant is not None:
        sources.append(grants.github_resources(grant))
    agent_ids = list(claims.chain.agent_ids) or ([claims.sub] if claims.sub.startswith("agt_") else [])
    for aid in agent_ids:
        p = passports.get(aid, db=db)
        sources.append(((p.external_ceiling if p else {}) or {}).get("github") or {})
    needs = (claims.task.resources or {}).get("github_permissions")
    if isinstance(needs, Mapping) and needs.get("workflows") == "write":
        # THE OPT-IN IS THE GRANT (services/ci_gate.py): when every repository of this run has
        # "Builds may change CI workflows" on (Owner/Admin, step-up) and the identity policy
        # allows it, the grant and every ceiling in the chain hold workflows: write FOR THIS RUN'S
        # REPOSITORIES ONLY. Read live, so turning the opt-in off withdraws it at the next mint.
        from ..services.ci_gate import opt_in_grants

        try:
            raise_wf = opt_in_grants(db, claims.org_id, claims.task.project_id,
                                     run_repos(claims.task))
        except Exception:  # noqa: BLE001 — unreadable: nothing is raised
            raise_wf = False
        if raise_wf:
            sources = [{**s, "workflows": "write"} for s in sources]
    # A run that declared no needs gets READ ONLY, never the grant's full GitHub authority (#M):
    # a build declares what it writes (runs.BUILD_GITHUB_NEEDS); a step that says nothing reads.
    sources.append(needs if isinstance(needs, Mapping) else DEFAULT_NEEDS)
    keys = set().union(*[set(s) for s in sources]) if sources else set()
    out: dict[str, str] = {}
    for key in keys:
        if key not in grants.GITHUB_PERMISSIONS:
            continue
        level = min(LEVELS.get(str(s.get(key, "none")), 0) for s in sources)
        if level:
            out[key] = NAMES[level]
    out["metadata"] = "read"
    return out


def push_ref_pattern(claims: RunTokenClaims, *, db: Any) -> str:
    """Run tokens push only to `refs/heads/boss/<run-id>-*` (§7.9); the passport may narrow further."""
    safe = claims.task.run_id.replace(":", "-").replace("/", "-").replace("#", "-")
    return f"refs/heads/boss/{safe}-*"


# ---- per-run tokens: minted lazily, held in memory, revoked at run end ----------------------------------

_RUN_TOKENS: dict[str, list[InstallationToken]] = {}
_lock = threading.Lock()


def mint_for_run(claims: RunTokenClaims, *, task: TaskBinding, db: Any):
    """A short-lived installation token for this run's repos, with the run's minimum permissions.
    Re-checks the grant's repos and the user-repo-access guard at run start."""
    from . import grants, vault

    repos = run_repos(task)
    if not repos:
        raise GitHubRefused("no_repo")
    # THE RUN'S GIT SCOPE (identity/repo_scope.py, the one check every git provider shares):
    # the registry (a repository the operator unticked, or one GitHub no longer lists, is out of
    # the next mint — a run already holding a token keeps it until it ends), the change set's
    # grant (a multi-repo build reaches only its app's repositories) and, on someone's behalf,
    # the person's grant.
    from . import repo_scope

    grant = grants.load(claims.grant_id, db=db)
    reason = repo_scope.refusal(db, provider=repo_scope.GITHUB, org_id=claims.org_id,
                                run_id=task.run_id, grant=grant, obo=claims.mode.value == "obo",
                                repos=repos)
    if reason:
        raise GitHubRefused(reason)
    if claims.mode.value == "obo":
        gh = grants.github_resources(grant)
        # At run start the guard asks GitHub NOW (no 15-minute cache): access the person lost a
        # minute ago is not lent to their agent.
        grants.check_grant_repo_access(grant, claims.org_id, claims.sub, gh, db=db, use_cache=False)
    perms = run_permissions(claims, db=db)
    if set(perms) == {"metadata"}:
        raise GitHubRefused("no_github_permissions")
    tok = _credential_for_run(claims, repos, perms, db=db)
    with _lock:
        _RUN_TOKENS.setdefault(task.run_id, []).append(tok)
    return vault.ShortLivedCredential(token=tok.token, expires_at=tok.expires_at, provider="github",
                                      scopes=frozenset(f"{k}:{v}" for k, v in perms.items()))


def _credential_for_run(claims: RunTokenClaims, repos: list[str], perms: Mapping[str, str], *,
                        db: Any) -> InstallationToken:
    """WHICH GitHub credential egress uses for this run (Setup › Repo; github_setup):
      1. the person's own connection, when their grant says "act as me on GitHub";
      2. the connection the repos are BOUND to, when every one of this run's repos is bound to
         the same usable project connection (github_repository_bindings, BOSSAPP-1027);
      3. the org's GitHub App, when its installations COVER these repos: an installation token
         for exactly these repos and permissions;
      4. the org's fine-grained token, only when it was given for every one of these repos.
    A credential resolves by the repository's own linkage, never by provider priority (as a PR's
    repo does since BOSSAPP-990): "an App installation exists" must never beat the token that
    actually covers the repo. None of them ever reaches the sandbox: egress injects it and
    applies every rule to the request."""
    from . import grants, github_setup, tokens, vault

    if claims.mode.value == "obo" and claims.grant_id and grants.allows_as_user(claims.grant_id, "github", db=db):
        try:
            cred = vault.get_credential(vault.ConnectionRef("github", claims.sub),
                                        vault.CredentialPurpose.GITHUB_AS_USER,
                                        ctx=tokens.context_for(claims, db=db), db=db)
        except (vault.VaultNotFound, vault.VaultNeedsReauth):
            raise GitHubRefused("as_me_not_connected", 409) from None
        # A person's linked account is on the install's GitHub.
        return InstallationToken(token=github_urls.tag(cred.token, api_base()),
                                 expires_at=cred.expires_at, repositories=tuple(repos),
                                 permissions=dict(perms), kind="as_me")
    bound = _bound_connection_token(claims, repos, db=db)
    if bound:
        return InstallationToken(token=bound, expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
                                 repositories=tuple(repos), permissions=dict(perms), kind="connection")
    ready = github_setup.app_ready(db, claims.org_id)
    if ready and _app_covers(db, claims.org_id, repos):
        return mint_installation_token(repos, perms, db=db)
    # An org may hold several tokens (one per GitHub account, BOSSAPP-808): the one that covers
    # this run's repos is used; none covering them is the same refusal as before.
    org = (github_setup.org_token_for(db, repos, claims.org_id) if repos
           else github_setup.org_token(db, claims.org_id))
    if org is not None:
        return InstallationToken(token=github_urls.tag(vault.org_github_token(org["id"], db=db),
                                                       api_base()),
                                 expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
                                 repositories=tuple(repos), permissions=dict(perms), kind="org_token")
    if github_setup.org_token(db, claims.org_id) is not None:
        raise GitHubRefused("repo_outside_org_token")
    if ready:
        # The App is installed, just not on the account that owns these repos, and nothing else
        # covers them: the honest refusal, never a doomed mint against the wrong installation.
        raise GitHubRefused("app_not_installed")
    raise GitHubRefused("github_not_connected", 503)


def _bound_connection_token(claims: RunTokenClaims, repos: list[str], *, db: Any) -> Optional[str]:
    """(See below.) The token comes back TAGGED with THAT connection's API base
    (github_urls.GitHubCredential, BOSSAPP-1286): a GHES connection's token is a GHES credential,
    and the send points refuse it anywhere else."""
    return _bound_connection_credential(claims, repos, db=db)


def _bound_connection_credential(claims: RunTokenClaims, repos: list[str], *,
                                 db: Any) -> Optional[str]:
    """The credential of the ONE project connection every one of this run's repos is bound to
    (github_repository_bindings.connection_id), or None (BOSSAPP-1027).

    The binding names the account that connected the repository — a second GitHub account's
    token, connected minutes ago with its access check green, was never consulted because "the
    App is installed" won the ladder, and the KG indexer's fetch 403'd at egress. A connection's
    credential serves only repositories bound to it: one unbound repo in the set, or a second
    connection, and the rest of the ladder decides. The Setup App's own connections
    (credential_ref identity_github:app) fall through too: the App step mints repo-scoped, with
    the run's permissions, where this would hand over a control-plane token."""
    project_id = getattr(claims.task, "project_id", None)
    if not project_id or not repos:
        return None
    from sqlalchemy import text

    from . import github_setup

    wanted = sorted({str(r).strip().lower() for r in repos})

    def resolve() -> Optional[str]:
        rows = db.execute(text(
            "SELECT lower(b.full_name) AS full_name, b.connection_id, c.credential_ref, "
            "c.api_base_url "
            "FROM github_repository_bindings b JOIN github_connections c ON c.id = b.connection_id "
            "WHERE b.project_id = :p AND b.status = 'active' AND c.status IN ('configured', 'active') "
            "AND lower(b.full_name) = ANY(:r)"), {"p": project_id, "r": wanted}).mappings().all()
        if {r["full_name"] for r in rows} != set(wanted) or len({r["connection_id"] for r in rows}) != 1:
            return None
        if any(str(r["credential_ref"]) == "identity_github:app" for r in rows):
            return None
        from ..config import get_settings
        from ..services.github_connections import GitHubConnectionService

        owner, _, name = wanted[0].partition("/")
        token = GitHubConnectionService(get_settings()).token_for_repository(
            db, project_id=project_id, owner=owner, repo=name) or None
        # Tagged at its source by where the secret lives (token_for_repository); an install env
        # token named by a GHES connection stays the install's and the send check refuses it.
        return token or None

    # An older schema has no bindings, and an unreadable secret is not a reason to refuse here:
    # the rest of the ladder decides. The savepoint keeps a failed read out of the transaction.
    return github_setup._savepoint(db, resolve, None)  # noqa: SLF001 — the module's own guard


def _app_covers(db: Any, org_id: Optional[str], repos: list[str]) -> bool:
    """The App is installed on every account that owns one of `repos` (BOSSAPP-1027). `app_ready`
    says an installation EXISTS somewhere; only an installation on the owner's account can mint
    for the repo, so "exists" never arbitrates: a repo owned by an account that only connected a
    token falls through to that token. An env-configured App, or an install that recorded no
    account logins (older installs), keeps the old behaviour: the App answers."""
    from . import github_setup

    cfg = github_setup.app_config(db, org_id)
    if cfg.get("source") != "setup":
        return True
    known = {str(r.get("account_login") or "").lower() for r in github_setup.recorded_installations(db, org_id)}
    known.add(str(cfg.get("account_login") or "").lower())
    known.discard("")
    if not known:
        return True
    return {r.split("/", 1)[0].lower() for r in repos if "/" in r} <= known


def cached_for_run(run_id: str) -> Optional[InstallationToken]:
    with _lock:
        toks = [t for t in _RUN_TOKENS.get(run_id, []) if t.kind != CONTROL_PLANE_KIND  # the worker's, never egress's
                and t.expires_at - datetime.now(timezone.utc) > timedelta(minutes=5)]
    return toks[-1] if toks else None


def revoke_runs(run_ids: list[str], reason: str = "") -> int:
    """Revoke at GitHub every installation token minted for these runs or their children."""
    with _lock:
        doomed: list[InstallationToken] = []
        for rid in list(_RUN_TOKENS):
            if any(rid == r or rid.startswith(r + "/") for r in run_ids):
                doomed.extend(_RUN_TOKENS.pop(rid))
    count = 0
    for tok in doomed:
        if tok.kind not in ("installation", CONTROL_PLANE_KIND):
            continue                         # a person's or the org's own token is never revoked by a run
        if revoke_installation_token(tok.token):
            count += 1
    return count


def install_cascade_hook() -> None:
    from . import cascade

    cascade.register_after_commit(revoke_runs)


# ---- the user's own GitHub identity -----------------------------------------------------------------

def user_repo_access(person_id: str, repo: str, need: str, *, db: Any) -> Optional[bool]:
    """`need` is "pull" or "push". Checked with the person's own token (one read-only GET); no
    token means no. True / False, or None when GitHub did not answer the question (a 5xx, a rate
    limit): the consent refuses that all the same; the pre-check reports it as unknown."""
    from . import vault

    token = vault.token_for_access_check(person_id, provider="github", db=db)
    if not token:
        return False
    resp = _call("GET", f"/repos/{repo}", token=token)
    if resp.status in (401, 403, 404):
        return False
    if resp.status != 200:
        return None
    perms = (resp.json() or {}).get("permissions") or {}
    if need == "push":
        return bool(perms.get("push") or perms.get("maintain") or perms.get("admin"))
    return bool(perms.get("pull") or perms.get("push") or perms.get("admin"))


def user_has_repo_access(person_id: str, repo: str, need: str, *, db: Any) -> bool:
    """user_repo_access, where anything but a yes is a no."""
    return user_repo_access(person_id, repo, need, db=db) is True


def _oauth_refresh(refresh_token: str) -> tuple[str, Optional[str], int]:
    from . import vault

    cid, secret = _client_credentials()
    if not cid or not secret:
        # A device-flow sign-in (github_device) used the PUBLISHED App, whose secret no install
        # holds: ask with the client id alone. GitHub refusing it is needs_reauth (sign in again).
        cid, secret = os.environ.get(CLIENT_ID_ENV) or cid, None
    if not cid:
        raise vault.RefreshRejected("client_not_configured")
    from urllib.parse import urlencode

    fields = {"client_id": cid, **({"client_secret": secret} if secret else {}),
              "grant_type": "refresh_token", "refresh_token": refresh_token}
    body = urlencode(fields)
    resp = TRANSPORT("POST", github_urls.oauth_access_token(),
                     {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
                     body.encode())
    data = resp.json() if resp.status == 200 else {}
    if not data or data.get("error") or not data.get("access_token"):
        # bad_refresh_token = revoked, expired, or ALREADY USED (GitHub rotates): reuse detection.
        raise vault.RefreshRejected(str(data.get("error") or resp.status))
    return (github_urls.tag(str(data["access_token"]), api_base()), data.get("refresh_token"),
            int(data.get("expires_in") or 28800))


def _oauth_revoke(access_token: str, refresh_token: Optional[str]) -> None:
    cid, secret = _client_credentials()
    if not cid or not secret:
        return
    basic = github_urls.tag(base64.b64encode(f"{cid}:{secret}".encode()).decode(), api_base())
    _call("DELETE", f"/applications/{cid}/grant", token=basic, scheme="Basic",
          body={"access_token": access_token})


def install_provider_hooks() -> None:
    from . import vault

    vault.REFRESHERS.setdefault("github", _oauth_refresh)
    vault.REVOKERS.setdefault("github", _oauth_revoke)


def commit_trailers(*, person_name: str, person_email: Optional[str], grant_id: Optional[str], run_id: str) -> str:
    """`On-behalf-of: Alice <alice@acme.com>` and `Boss-Lineage: dlg_…/run_…` (§7.9)."""
    who = f"{person_name} <{person_email}>" if person_email else person_name
    return f"On-behalf-of: {who}\nBoss-Lineage: {grant_id or 'autonomous'}/{run_id}"


# ---- connecting a person's own GitHub (user-to-server OAuth) ---------------------------------------------

def _web_base() -> str:
    from .github_setup import web_base

    return web_base()


def _client_credentials() -> tuple[Optional[str], Optional[str]]:
    """The App's OAuth client: the env (an operator's explicit setting) or the App made in Setup."""
    cid, secret = os.environ.get(CLIENT_ID_ENV), os.environ.get(CLIENT_SECRET_ENV)
    if cid and secret:
        return cid, secret
    try:
        from ..db import begin
        from .github_setup import app_config, client_secret

        with begin() as db:
            return app_config(db)["client_id"], client_secret(db)
    except Exception:  # noqa: BLE001 — not configured
        return None, None


STATE_TTL_SECONDS = 600


def _state_mac(payload: str) -> str:
    import hashlib
    import hmac

    from . import vault

    return jwks.b64u(hmac.new(vault.derived_key("oauth-state"), payload.encode(), hashlib.sha256).digest())


def oauth_state(person_id: str, provider: str = "github", *, now: Optional[int] = None) -> str:
    """Signed, expiring, single-use (checked at the callback), bound to the person who asked."""
    import secrets as _secrets

    now = int(time.time()) if now is None else now
    payload = jwks.b64u(json.dumps({"p": person_id, "v": provider, "e": now + STATE_TTL_SECONDS,
                                    "n": _secrets.token_urlsafe(12)}, separators=(",", ":")).encode())
    return f"{payload}.{_state_mac(payload)}"


def authorize_url(person_id: str, redirect_uri: str) -> str:
    from urllib.parse import urlencode

    cid = _client_credentials()[0]
    if not cid:
        raise GitHubRefused("provider_not_configured", 409)
    q = urlencode({"client_id": cid, "redirect_uri": redirect_uri, "state": oauth_state(person_id),
                   "allow_signup": "false"})
    return f"{github_urls.oauth_authorize()}?{q}"


def complete_oauth(*, person_id: str, org_id: str, code: str, state: str, redirect_uri: str, db: Any) -> str:
    """Verify the state (signature, expiry, the SAME person, single use), exchange the code, store
    the token and its rotating refresh in the vault. Returns the vault item id."""
    import hmac
    from urllib.parse import urlencode

    from sqlalchemy import text

    from . import audit, vault

    try:
        payload, mac = state.split(".", 1)
        data = json.loads(jwks.b64u_decode(payload))
    except Exception as exc:  # noqa: BLE001
        raise GitHubRefused("bad_state", 400) from exc
    if not hmac.compare_digest(mac, _state_mac(payload)) or data.get("p") != person_id or data.get("v") != "github":
        raise GitHubRefused("bad_state", 400)
    if int(data.get("e", 0)) < int(time.time()):
        raise GitHubRefused("state_expired", 400)
    fresh = db.execute(text("INSERT INTO identity_dpop_replay (jkt, jti, expires_at) VALUES ('oauth-state', :n, "
                            "to_timestamp(:e)) ON CONFLICT DO NOTHING RETURNING 1"),
                       {"n": str(data.get("n")), "e": int(data["e"])}).scalar()
    if not fresh:
        raise GitHubRefused("state_replayed", 400)
    cid, secret = _client_credentials()
    if not cid or not secret:
        raise GitHubRefused("provider_not_configured", 409)
    body = urlencode({"client_id": cid, "client_secret": secret, "code": code, "redirect_uri": redirect_uri}).encode()
    resp = TRANSPORT("POST", github_urls.oauth_access_token(),
                     {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"}, body)
    tok = resp.json() if resp.status == 200 else {}
    if not tok or tok.get("error") or not tok.get("access_token"):
        raise GitHubRefused("code_exchange_failed", 400)
    me = _call("GET", "/user", token=github_urls.tag(str(tok["access_token"]), api_base()))
    login = (me.json() or {}).get("login") if me.status == 200 else None
    item = vault.store(org_id=org_id, owner_principal_id=person_id, kind=vault.VaultItemKind.OAUTH_USER,
                       provider="github", secret=str(tok["access_token"]), refresh=tok.get("refresh_token"),
                       access_expires_at=(datetime.now(timezone.utc) + timedelta(seconds=int(tok["expires_in"])))
                       if tok.get("expires_in") else None,
                       provider_subject=login, connection_name="GitHub", db=db,
                       granted_scopes=[s for s in str(tok.get("scope") or "").split(",") if s])
    audit.record(audit.SecurityEvent(org_id=org_id, event_type="vault.connection.linked",
                                     outcome=audit.Outcome.SUCCESS, actor_principal_id=person_id, actor_kind="user",
                                     target_type="vault_item", target_id=item, details={"provider": "github"}), db=db)
    return item
