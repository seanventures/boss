"""Setup: one view, one checks endpoint, one connect per object.

`GET /v1/setup` renders `setup_view.build` — no network, no decryption. Every mutation returns
the same view, so the console replaces its state instead of judging anything itself. Probes and
credential writes live in `setup_actions`; this module is only the HTTP edge.

Mounted from main.py with the auth helpers injected, so this module does not import main.
"""
from __future__ import annotations

from boss_engine.identity import P, PublicReason, Scope, authenticated, permit, public  # noqa: E402,F401  (identity S2)
from typing import Any, Callable, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from boss_engine.db import background, begin

from ..schemas_setup import (
    BudgetBody, ChecksBody, ClaudeCredentialBody, JobBody, ModelConnectBody, ReleaseHoldBody, RepositoryAppBody, RepositorySelectBody, RepositorySigninBody,
    RepositoryTokenBody, RoutingBody, SetupView, SignInBody, SignInCodeBody, SignInSession,
    SourceModelBody, TryBody, dump,
)


class ClaudeTokenBody(BaseModel):
    """Setup › Models › Connect Claude: paste your token. Every field is optional and untyped
    on purpose: a 422 from the validator quotes the body it refused, and that body holds a
    credential. The route says what is missing in its own words instead."""

    model_config = {"extra": "ignore"}

    project_id: Any = None
    token: Any = None
    actor: Any = None
    scope: Any = None


class EngineCheckJobBody(BaseModel):
    """The worker's leased `engine.check` job."""

    job_id: str
    worker_id: str
    lease_token: str


def build_setup_router(
    *,
    engine,
    get_settings: Callable[[], Any],
    require_actor: Callable[..., None],
    principal: Callable[[], Optional[str]],
    require_reader: Optional[Callable[..., None]] = None,
) -> APIRouter:
    from boss_engine.services import setup_actions, setup_view

    router = APIRouter(tags=["setup"])

    def actor_for(claimed: Optional[str]) -> str:
        return str(principal() or claimed or "ceo").strip() or "ceo"

    def require_read(connection, project_id: str) -> None:
        """A READ IS NOT AN ACT: the view never calls a provider, decrypts nothing and records
        nothing, so it asks the project read the route's SETUP_READ names — not the actor
        binding plus entitlement_manage a write needs. Binding the actor here refused the
        documented key (boss-community.env.sh's BOSS_API_KEY) with 403 actor_mismatch.
        Naming a different actor still does: that name is not this principal."""
        from apps.api.app import identity_guard

        other = identity_guard.named_other_actor()
        if other:
            require_actor(connection, project_id, other, "entitlement_manage")
            return
        if require_reader is not None:
            require_reader(connection, project_id)
        else:
            require_actor(connection, project_id, actor_for(None), "entitlement_manage")

    def _signed_in_person() -> Optional[str]:
        """The PERSON behind this request (the identity context), whatever legacy member name the
        shadow-mode checks see. A repository picked after "Sign in with GitHub" uses their token."""
        try:
            from boss_engine.identity import lineage

            ctx = lineage.current_context()
        except Exception:  # noqa: BLE001
            return None
        pid = getattr(getattr(ctx, "principal", None), "id", None)
        return str(pid) if pid else None

    def view(connection, project_id: str) -> dict[str, Any]:
        return dump(setup_view.build(connection, get_settings(), project_id))

    def fail(error: setup_actions.SetupActionError):
        raise HTTPException(status_code=error.status, detail=error.detail) from error

    def models_target(connection, project_id: str, *, scope: Optional[str] = None,
                      source_id: str = "", actor: str = "setup") -> str:
        """Where a model connection write lands: the org's model home (every project of the
        org then holds a mirror, org_models.sync_sources), or this project with scope='project'
        or for a connection this project made itself."""
        from boss_engine.services import org_models

        try:
            return org_models.write_target(connection, project_id, scope=scope,
                                           source_id=source_id, actor=actor)
        except org_models.OrgModelsForbidden as error:
            raise HTTPException(status_code=403, detail={
                "state": "failed", "headline": "Org admin", "fix": str(error)}) from error

    def mirror(project_id: str) -> None:
        from boss_engine.services import org_models

        with begin(engine) as connection:
            org_models.sync_for(connection, project_id)

    def fresh_view(project_id: str) -> dict[str, Any]:
        with begin(engine) as connection:
            return view(connection, project_id)

    @router.get("/v1/setup", response_model=SetupView, response_model_by_alias=True)
    @permit(P.SETUP_READ, scope=Scope.project(query="project_id"))
    def get_setup(project_id: str) -> dict[str, Any]:
        """Setup, decided once on the server. Never touches the network."""
        with begin(engine) as connection:
            require_read(connection, project_id)
            return view(connection, project_id)

    @router.post("/v1/setup/checks", response_model=SetupView, response_model_by_alias=True)
    @permit(P.SETUP_CHECK, scope=Scope.project(body="project_id"))
    def post_checks(body: ChecksBody) -> dict[str, Any]:
        """Prove things now and record when: GitHub's three probes, one question per model."""
        actor = actor_for(body.actor)
        with background():
            with begin(engine) as connection:
                require_actor(connection, body.project_id, actor, "entitlement_manage")
                should_run = setup_actions.first_press(body.project_id, body.idempotency_key)
            if should_run:
                try:
                    setup_actions.run_checks_phased(engine, get_settings(), body.project_id,
                                                    body.target, actor=actor)
                except setup_actions.SetupActionError as error:
                    fail(error)
            return fresh_view(body.project_id)

    @router.post("/v1/setup/subscriptions/keep-alive")
    @permit(P.SETUP_MANAGE, scope=Scope.project(body="project_id"))
    def post_subscription_keepalive(body: ChecksBody) -> dict[str, Any]:
        """Hourly control-plane sweep: ping every connected subscription login, refresh one
        near expiry, flip a dead one to login_expired, ask once."""
        from boss_engine.services import subscription_keepalive

        actor = actor_for(body.actor)
        with background():
            with begin(engine) as connection:
                require_actor(connection, body.project_id, actor, "entitlement_manage")
            return subscription_keepalive.sweep(engine, get_settings(), body.project_id)

    @router.post("/v1/setup/repository/token")
    @permit(P.GITHUB_CONNECT, scope=Scope.project(body="project_id"))
    def post_repository_token(body: RepositoryTokenBody) -> dict[str, Any]:
        """Check a pasted GitHub token, keep it, and list the repositories it can see."""
        actor = actor_for(body.actor)
        with begin(engine) as connection:
            require_actor(connection, body.project_id, actor, "github_manage")
            try:
                return setup_actions.repository_token(
                    connection, get_settings(), body.project_id, body.token,
                    connection_id=body.connection_id,
                    accept_database_fallback=body.accept_database_fallback, actor=actor,
                    server_url=body.server_url)
            except setup_actions.SetupActionError as error:
                fail(error)
        raise AssertionError("unreachable")

    @router.post("/v1/setup/repository/app")
    @permit(P.GITHUB_CONNECT, scope=Scope.project(body="project_id"))
    def post_repository_app(body: RepositoryAppBody) -> dict[str, Any]:
        """Use the GitHub App connected in GitHub access: list what it can reach (no token)."""
        actor = actor_for(body.actor)
        with begin(engine) as connection:
            require_actor(connection, body.project_id, actor, "github_manage")
            try:
                return setup_actions.repository_from_app(connection, get_settings(), body.project_id,
                                                         actor=actor)
            except setup_actions.SetupActionError as error:
                fail(error)
        raise AssertionError("unreachable")

    @router.post("/v1/setup/repository/signin")
    @permit(P.GITHUB_CONNECT, scope=Scope.project(body="project_id"))
    def post_repository_signin(body: RepositorySigninBody) -> dict[str, Any]:
        """After "Sign in with GitHub": list what THIS person can push to where BOSS is installed,
        and keep one project connection that uses their own sign-in (never the org's token)."""
        actor = actor_for(body.actor)
        person = _signed_in_person() or str(principal() or "")
        with begin(engine) as connection:
            require_actor(connection, body.project_id, actor, "github_manage")
            try:
                return setup_actions.repository_from_signin(connection, get_settings(), body.project_id,
                                                            person_id=person, actor=actor)
            except setup_actions.SetupActionError as error:
                fail(error)
        raise AssertionError("unreachable")

    @router.get("/v1/setup/repository/repos")
    @permit(P.GITHUB_READ, scope=Scope.project(query="project_id"))
    def get_repository_repos(project_id: str, connection_id: str) -> dict[str, Any]:
        """`+ Add repo`: what the stored token can see. Asks GitHub; the view never does."""
        with begin(engine) as connection:
            require_actor(connection, project_id, actor_for(None), "github_manage")
            try:
                return setup_actions.connection_repos(connection, get_settings(), project_id,
                                                      connection_id)
            except setup_actions.SetupActionError as error:
                fail(error)
        raise AssertionError("unreachable")

    @router.get("/v1/setup/repository/available")
    @permit(P.GITHUB_READ, scope=Scope.project(query="project_id"))
    def get_repository_available(project_id: str) -> dict[str, Any]:
        """`+ Add repo`: every connected account's repositories, grouped by account (this
        project's connections and the org's GitHub App). Asks GitHub; the view never does."""
        with begin(engine) as connection:
            require_actor(connection, project_id, actor_for(None), "github_manage")
            return setup_actions.available_repositories(connection, get_settings(), project_id)

    @router.post("/v1/setup/repository/select", response_model=SetupView,
                 response_model_by_alias=True)
    @permit(P.REPOSITORY_REGISTER, scope=Scope.project(body="project_id"))
    def post_repository_select(body: RepositorySelectBody) -> dict[str, Any]:
        """Bind a repository from the picker, then run its three checks."""
        actor = actor_for(body.actor)
        with begin(engine) as connection:
            require_actor(connection, body.project_id, actor, "github_manage")
            try:
                # A repository the org's GitHub App reaches binds through this project's App
                # connection, made first when there is none (`org_app`, from Add repo).
                connection_id = setup_actions.resolve_pick_connection(
                    connection, get_settings(), body.project_id, body.connection_id, actor=actor)
                setup_actions.select_repository(
                    connection, get_settings(), body.project_id, connection_id,
                    body.full_name, make_default=body.make_default, actor=actor)
            except setup_actions.SetupActionError as error:
                fail(error)
            except ValueError as error:
                raise HTTPException(status_code=422, detail={
                    "state": "no_access", "headline": "No access", "fix": str(error)[:200],
                }) from error
        return fresh_view(body.project_id)

    @router.post("/v1/setup/repository/{binding_id}/default", response_model=SetupView,
                 response_model_by_alias=True)
    @permit(P.REPOSITORY_MANAGE, scope=Scope.project(query="project_id"))
    def post_repository_default(binding_id: str, project_id: str,
                                actor: Optional[str] = None) -> dict[str, Any]:
        who = actor_for(actor)
        with begin(engine) as connection:
            require_actor(connection, project_id, who, "github_manage")
            setup_actions.make_default(connection, project_id, binding_id, actor=who)
        return fresh_view(project_id)

    @router.delete("/v1/setup/repository/{binding_id}", response_model=SetupView,
                   response_model_by_alias=True)
    @permit(P.REPOSITORY_MANAGE, scope=Scope.project(query="project_id"))
    def delete_repository(binding_id: str, project_id: str,
                          actor: Optional[str] = None) -> dict[str, Any]:
        who = actor_for(actor)
        with begin(engine) as connection:
            require_actor(connection, project_id, who, "github_manage")
            try:
                setup_actions.remove_repository(connection, project_id, binding_id, actor=who)
            except setup_actions.SetupActionError as error:
                fail(error)
        return fresh_view(project_id)

    @router.post("/v1/setup/models", response_model=SetupView, response_model_by_alias=True)
    @permit(P.MODEL_PROVIDER_MANAGE, scope=Scope.project(body="project_id"))
    def post_models(body: ModelConnectBody) -> dict[str, Any]:
        """Store a model credential and prove it: one budgeted, receipted question."""
        actor = actor_for(body.actor)
        # The committed proof receipt decides replay across processes/restarts.
        # A short in-process cache must not hide a refused or changed request.
        with begin(engine) as connection:
            require_actor(connection, body.project_id, actor, "entitlement_manage")
            target = models_target(connection, body.project_id, scope=body.scope,
                                   source_id=body.source_id or "", actor=actor)
        with begin(engine) as connection:
            try:
                setup_actions.connect_model(
                    connection, get_settings(), target, provider=body.provider,
                    kind=body.kind, api_key=body.api_key or "",
                    credential=body.credential or "",
                    credential_file=body.credential_file or "",
                    base_url=body.base_url or "", model=body.model or "",
                    accept_database_fallback=body.accept_database_fallback, actor=actor,
                    replace_source_id=body.source_id or "",
                    intent=body.idempotency_key or "")
            except setup_actions.SetupActionError as error:
                fail(error)
        mirror(target)
        return fresh_view(body.project_id)

    @router.post("/v1/setup/engine-check/execute")
    @permit(P.WORKER_LEASE)
    def engine_check_execute(body: EngineCheckJobBody) -> dict[str, Any]:
        """The worker hands its leased `engine.check` job here: the CLIs and the sandbox helper
        are in this container. The check runs under a build's sandbox uid (engine_policy),
        fenced by the lease; it holds no transaction while it runs."""
        from apps.api.app.main import require_worker_principal
        from boss_engine.services import engine_policy

        require_worker_principal()
        with background():
            return engine_policy.execute_job(engine, get_settings(), job_id=body.job_id,
                                             worker_id=body.worker_id, lease_token=body.lease_token)

    # ── Subscription sign-in inside the BOSS server (subscription_sign_in) ────────────────────
    # The ONE subscription route: the provider's own login runs here as the API process user;
    # the person opens the printed link and enters the printed code. Connect (POST
    # /v1/setup/models, kind subscription, no credential) then proves it. Same permission as
    # that connect: signing a subscription in changes what this install's models can run on.

    def sign_in_failed(error) -> None:
        raise HTTPException(status_code=error.status, detail=error.detail) from error

    @router.post("/v1/setup/sign-in", response_model=SignInSession)
    @permit(P.MODEL_PROVIDER_MANAGE, scope=Scope.project(body="project_id"))
    def post_sign_in(body: SignInBody) -> dict[str, Any]:
        """Start the provider's own login (codex | claude_code | grok) inside BOSS, or return
        the live one. Already signed in answers `signed_in` at once."""
        from boss_engine.services import subscription_sign_in as sign_in

        actor = actor_for(body.actor)
        try:
            provider = sign_in.normalize_provider(body.provider)
        except sign_in.SignInError as error:
            sign_in_failed(error)
        with begin(engine) as connection:
            require_actor(connection, body.project_id, actor, "entitlement_manage")
            # The org's model home holds the connection (read only: never sets a home).
            from boss_engine.services import org_models

            org_id = org_models.org_of(connection, body.project_id)
            try:
                home = org_models.home_project(connection, org_id)
            except Exception:  # noqa: BLE001
                home = None
            rejected = sign_in.last_login_rejected(connection, [body.project_id, home or ""],
                                                   provider, get_settings())
        # Claude Code's sign-in (`claude setup-token`) PRINTS a long-lived token: it is stored
        # here on the server, under the org's model home, and never reaches the browser.
        store = None
        target_pool = None
        if sign_in.LOGINS[provider].captures_token:
            if body.add_account:
                # BOSSAPP-1343: another seat, stored as its own pool member; account 1 stays.
                from boss_engine.services import subscription_pools as pools

                # The ORG's pool needs entitlement:manage at org level; without it the new seat
                # goes in this project's own pool (BOSSAPP-1343 review).
                from fastapi import HTTPException as _Refused

                from .identity_access import require_permission

                try:
                    require_permission(None, P.ENTITLEMENT_MANAGE, None,
                                       label="subscription_pools.org")
                    pool_scope = "org"
                except _Refused:
                    pool_scope = "project"
                target_pool = f"org:{org_id}" if pool_scope == "org" else f"project:{body.project_id}"
                store = pools.sign_in_store(engine, get_settings(), body.project_id, actor,
                                            provider, body.account_label, scope=pool_scope)
            else:
                from boss_engine.services.claude_credential import sign_in_store

                store = sign_in_store(engine, get_settings(), home or body.project_id, actor)
        try:
            return sign_in.start(provider, project_id=body.project_id, actor=actor,
                                 org_id=org_id, settings=get_settings(), login_rejected=rejected,
                                 fresh=bool(body.fresh), store=store,
                                 add_account=bool(body.add_account and store is not None),
                                 target_pool=target_pool)
        except sign_in.SignInError as error:
            sign_in_failed(error)
        raise AssertionError("unreachable")

    @router.get("/v1/setup/sign-in/{sign_in_id}", response_model=SignInSession)
    @permit(P.MODEL_PROVIDER_MANAGE, scope=Scope.project(query="project_id"))
    def get_sign_in(sign_in_id: str, project_id: str) -> dict[str, Any]:
        from boss_engine.services import subscription_sign_in as sign_in

        with begin(engine) as connection:
            require_actor(connection, project_id, actor_for(None), "entitlement_manage")
        try:
            return sign_in.status(sign_in_id)
        except sign_in.SignInError as error:
            sign_in_failed(error)
        raise AssertionError("unreachable")

    @router.post("/v1/setup/sign-in/{sign_in_id}/code", response_model=SignInSession)
    @permit(P.MODEL_PROVIDER_MANAGE, scope=Scope.project(body="project_id"))
    def post_sign_in_code(sign_in_id: str, body: SignInCodeBody) -> dict[str, Any]:
        """The code the sign-in page showed (Claude), handed to the provider's own login."""
        from boss_engine.services import subscription_sign_in as sign_in

        with begin(engine) as connection:
            require_actor(connection, body.project_id, actor_for(body.actor),
                          "entitlement_manage")
        try:
            return sign_in.submit_code(sign_in_id, body.code)
        except sign_in.SignInError as error:
            sign_in_failed(error)
        raise AssertionError("unreachable")

    @router.delete("/v1/setup/sign-in/{sign_in_id}", response_model=SignInSession)
    @permit(P.MODEL_PROVIDER_MANAGE, scope=Scope.project(query="project_id"))
    def delete_sign_in(sign_in_id: str, project_id: str,
                       actor: Optional[str] = None) -> dict[str, Any]:
        from boss_engine.services import subscription_sign_in as sign_in

        with begin(engine) as connection:
            require_actor(connection, project_id, actor_for(actor), "entitlement_manage")
        try:
            return sign_in.cancel(sign_in_id)
        except sign_in.SignInError as error:
            sign_in_failed(error)
        raise AssertionError("unreachable")

    # ── Connect Claude: paste your token (claude_token_paste) ─────────────────────────────────
    # For a token `claude setup-token` printed elsewhere (an organiser's machine). Checked with
    # one cheap auth call BEFORE anything is stored; stored only in the vault; never answered.

    def token_refused(error) -> None:
        raise HTTPException(status_code=error.status, detail=error.detail) from None

    def known_project(connection, raw: Any) -> str:
        """THE BOUNDARY for the project a token is for: the request's value is held to the id
        shape, then looked up, and only the id THE DATABASE returns goes any deeper — into the
        secret key, the store's path, the org's model home and the events. The request's own
        string never does."""
        from boss_engine.services.claude_token_paste import known_project_id

        found = known_project_id(connection, raw)
        if found is None:
            raise HTTPException(status_code=404, detail={
                "state": "failed", "headline": "No such project",
                "fix": "Send the id of a project on this install. Nothing was stored."})
        return found

    #: The only scopes a write may name; anything else is "the default".
    token_scopes = {"project": "project", "org": "org"}

    @router.post("/v1/setup/claude-token", response_model=SetupView,
                 response_model_by_alias=True)
    @permit(P.MODEL_PROVIDER_MANAGE, scope=Scope.project(body="project_id"))
    def post_claude_token(body: ClaudeTokenBody) -> dict[str, Any]:
        """Check the pasted Claude token, store it in the vault, record the subscription."""
        from boss_engine.services import claude_token_paste

        if not (isinstance(body.project_id, str) and body.project_id.strip()):
            raise HTTPException(status_code=422, detail={
                "state": "failed", "headline": "project_id is required",
                "fix": "Send the project this token is for. Nothing was stored."})
        try:
            # Validated and rebuilt from the allowed pattern; the raw body value stops here.
            token = claude_token_paste.normalize_token(body.token)
        except claude_token_paste.PasteRefused as error:
            token_refused(error)
        scope = token_scopes.get(body.scope) if isinstance(body.scope, str) else None
        # The actor is the authenticated principal, never a name from the body.
        actor = actor_for(None)
        with begin(engine) as connection:
            project_id = known_project(connection, body.project_id)
            require_actor(connection, project_id, actor, "entitlement_manage")
            target = models_target(connection, project_id, scope=scope,
                                   source_id="anthropic_claude_code", actor=actor)
        try:
            with begin(engine) as connection:
                claude_token_paste.connect(connection, get_settings(), target, token,
                                           actor=actor)
        except claude_token_paste.PasteRefused as error:
            token_refused(error)
        setup_view.forget_cached("cli")
        mirror(target)
        return fresh_view(project_id)

    @router.delete("/v1/setup/claude-token", response_model=SetupView,
                   response_model_by_alias=True)
    @permit(P.MODEL_PROVIDER_MANAGE, scope=Scope.project(query="project_id"))
    def delete_claude_token(project_id: str) -> dict[str, Any]:
        """Forget the stored Claude token (the vault value and its reference)."""
        from boss_engine.services import claude_token_paste

        who = actor_for(None)
        with begin(engine) as connection:
            known = known_project(connection, project_id)
            require_actor(connection, known, who, "entitlement_manage")
            target = models_target(connection, known, source_id="anthropic_claude_code",
                                   actor=who)
        with begin(engine) as connection:
            claude_token_paste.remove(connection, get_settings(), target, actor=who)
        setup_view.forget_cached("cli")
        mirror(target)
        return fresh_view(known)

    @router.post("/v1/setup/holds/{receipt_id}/release", response_model=SetupView,
                 response_model_by_alias=True)
    @permit(P.ENTITLEMENT_MANAGE, scope=Scope.project(body="project_id"))
    def post_release_hold(receipt_id: str, body: ReleaseHoldBody) -> dict[str, Any]:
        """A person releases a held connection proof: settled (0 if the provider refused, else
        the shown estimate), its card closed, recorded with who and why."""
        from boss_engine.services.connection_spend import HoldRefused, release_hold

        actor = actor_for(body.actor)
        with begin(engine) as connection:
            require_actor(connection, body.project_id, actor, "entitlement_manage")
            try:
                release_hold(connection, get_settings(), body.project_id, receipt_id,
                             actor=actor, reason=body.reason)
            except HoldRefused as error:
                raise HTTPException(status_code=error.status, detail={
                    "state": "failed", "headline": "Hold not released", "fix": str(error),
                }) from error
        return fresh_view(body.project_id)

    @router.get("/v1/setup/holds/{receipt_id}")
    @permit(P.SETUP_READ, scope=Scope.project(query="project_id"))
    def get_hold(receipt_id: str, project_id: str) -> dict[str, Any]:
        """Review: the facts of one connection proof's receipt and what releasing it would do."""
        from boss_engine.services.connection_spend import HoldRefused, review_hold

        with begin(engine) as connection:
            require_actor(connection, project_id, actor_for(None), "entitlement_manage")
            try:
                return review_hold(connection, project_id, receipt_id)
            except HoldRefused as error:
                raise HTTPException(status_code=error.status, detail={
                    "state": "failed", "headline": "No such proof", "fix": str(error),
                }) from error

    @router.post("/v1/setup/models/{source_id}/model", response_model=SetupView,
                 response_model_by_alias=True)
    @permit(P.MODEL_PROVIDER_MANAGE, scope=Scope.project(body="project_id"))
    def post_source_model(source_id: str, body: SourceModelBody) -> dict[str, Any]:
        actor = actor_for(body.actor)
        with begin(engine) as connection:
            require_actor(connection, body.project_id, actor, "entitlement_manage")
            target = models_target(connection, body.project_id, source_id=source_id, actor=actor)
            try:
                setup_actions.set_source_model(connection, get_settings(), target,
                                               source_id, body.model, actor=actor)
            except setup_actions.SetupActionError as error:
                fail(error)
        mirror(target)
        return fresh_view(body.project_id)

    @router.delete("/v1/setup/models/{source_id}", response_model=SetupView,
                   response_model_by_alias=True)
    @permit(P.MODEL_PROVIDER_MANAGE, scope=Scope.project(query="project_id"))
    def delete_model(source_id: str, project_id: str, confirm: bool = False,
                     actor: Optional[str] = None) -> dict[str, Any]:
        who = actor_for(actor)
        with begin(engine) as connection:
            require_actor(connection, project_id, who, "entitlement_manage")
            target = models_target(connection, project_id, source_id=source_id, actor=who)
            try:
                setup_actions.remove_model(connection, get_settings(), target, source_id,
                                           confirm=confirm, actor=who)
            except setup_actions.SetupActionError as error:
                fail(error)
        mirror(target)
        return fresh_view(project_id)

    @router.get("/v1/setup/models/{provider}/catalogue")
    @permit(P.SETUP_READ, scope=Scope.project(query="project_id"))
    def get_model_catalogue(provider: str, project_id: str,
                            source_id: str = "") -> dict[str, Any]:
        """The provider's own model list, with the key this project stored for it — sent only
        to the address stored with that key. There is no base_url here: a URL from the request
        travels only with a key pasted in the same request (the POST below)."""
        with begin(engine) as connection:
            from apps.api.app import identity_guard

            require_actor(
                connection, project_id,
                identity_guard.named_other_actor() or actor_for(None), "entitlement_manage",
            )
            try:
                names, prices = setup_actions.model_catalogue_with_prices(
                    connection, get_settings(), project_id, provider, source_id=source_id)
            except setup_actions.SetupActionError as error:
                fail(error)
        return {"models": names, "prices": prices}

    @router.post("/v1/setup/models/{provider}/catalogue")
    @permit(P.MODEL_PROVIDER_MANAGE, scope=Scope.project(body="project_id"))
    def post_model_catalogue(provider: str, body: ModelConnectBody) -> dict[str, Any]:
        """The same list for a key that was just pasted and is not stored yet. A POST, so the
        key never travels in a URL."""
        with begin(engine) as connection:
            require_actor(connection, body.project_id, actor_for(body.actor),
                          "entitlement_manage")
            try:
                names, prices = setup_actions.model_catalogue_with_prices(
                    connection, get_settings(), body.project_id, provider,
                    api_key=body.api_key or "", base_url=body.base_url or "")
            except setup_actions.SetupActionError as error:
                fail(error)
        return {"models": names, "prices": prices}

    @router.put("/v1/setup/jobs/{job}", response_model=SetupView, response_model_by_alias=True)
    @permit(P.SETUP_MANAGE, scope=Scope.project(body="project_id"))
    def put_job(job: str, body: JobBody) -> dict[str, Any]:
        """Engine and model for one job, written together — or back to Auto."""
        actor = actor_for(body.actor)
        with begin(engine) as connection:
            require_actor(connection, body.project_id, actor, "providerops_manage")
            try:
                setup_actions.set_job(connection, get_settings(), body.project_id, job,
                                      body.choice.model_dump() if body.choice else None,
                                      actor=actor, scope=body.scope)
            except setup_actions.SetupActionError as error:
                fail(error)
        return fresh_view(body.project_id)

    @router.put("/v1/setup/claude-credential", response_model=SetupView,
                response_model_by_alias=True)
    @permit(P.SETUP_MANAGE, scope=Scope.project(body="project_id"))
    def put_claude_credential(body: ClaudeCredentialBody) -> dict[str, Any]:
        """Subscription first or API key first for Claude Code — the setting that decides who
        pays for every claude BOSS starts, which had no control in the console."""
        actor = actor_for(body.actor)
        with begin(engine) as connection:
            require_actor(connection, body.project_id, actor, "providerops_manage")
            try:
                setup_actions.set_claude_credential_order(
                    connection, get_settings(), body.project_id, body.order, actor=actor,
                    scope=body.scope)
            except setup_actions.SetupActionError as error:
                fail(error)
        return fresh_view(body.project_id)

    @router.put("/v1/setup/routing", response_model=SetupView, response_model_by_alias=True)
    @permit(P.SETUP_MANAGE, scope=Scope.project(body="project_id"))
    def put_routing(body: RoutingBody) -> dict[str, Any]:
        """Model routing (docs/product/MODEL_ROUTER.md): merge a change into the project's
        policy. A stale edit (another save since `version`) is refused with 409; a policy the
        router cannot route on is refused with 422 naming the field."""
        from boss_engine.services.model_router import store as router_store
        from boss_engine.services.model_router.policy import PolicyError

        actor = actor_for(body.actor)
        with begin(engine) as connection:
            require_actor(connection, body.project_id, actor, "providerops_manage")
            try:
                router_store.save_policy(connection, body.project_id, body.policy, actor=actor,
                                         settings=get_settings(),
                                         expected_version=body.version)
            except router_store.PolicyConflict as error:
                raise HTTPException(status_code=409, detail={
                    "headline": "Changed elsewhere", "message": str(error),
                    "version": error.current}) from error
            except (PolicyError, ValueError) as error:
                raise HTTPException(status_code=422, detail={
                    "headline": "Not saved", "message": str(error)}) from error
        return fresh_view(body.project_id)

    @router.post("/v1/setup/routing/catalogue", response_model=SetupView,
                 response_model_by_alias=True)
    @permit(P.MODEL_PROVIDER_MANAGE, scope=Scope.project(body="project_id"))
    def post_routing_catalogue(body: ChecksBody) -> dict[str, Any]:
        """Refresh OpenRouter's model list and prices with the project's stored key."""
        from boss_engine.services import openrouter_catalog

        actor = actor_for(body.actor)
        with begin(engine) as connection:
            require_actor(connection, body.project_id, actor, "entitlement_manage")
        openrouter_catalog.refresh(None, get_settings(), body.project_id, db_engine=engine)
        from boss_engine.services.model_router import store as router_store

        router_store.invalidate(body.project_id)
        return fresh_view(body.project_id)

    @router.get("/v1/model-routes")
    @permit(P.MODEL_PROVIDER_READ, scope=Scope.project(query="project_id"))
    def get_model_routes(project_id: str, unit_id: str) -> dict[str, Any]:
        """Why this model: every route the router chose for one run, thread or meeting."""
        from boss_engine.services.model_router.store import routes_for

        with begin(engine) as connection:
            if require_reader is not None:
                require_reader(connection, project_id)
            else:
                require_actor(connection, project_id, actor_for(None), "entitlement_manage")
            rows = [r for r in routes_for(connection, unit_id) if r.get("project_id") in
                    (None, project_id)]
        return {"unit_id": unit_id, "routes": rows}

    @router.get("/v1/setup/routing/outcomes")
    @permit(P.MODEL_PROVIDER_READ, scope=Scope.project(query="project_id"))
    def get_routing_outcomes(project_id: str, days: int = 30,
                             repo: Optional[str] = None) -> dict[str, Any]:
        """BOSSAPP-779/781: per-stage, per-task-type outcome priors table and shadow
        counterfactual summary for this project."""
        from boss_engine.services.model_router.outcomes import outcome_table_report
        from boss_engine.services.model_router.savings import shadow_summary

        days = max(1, min(365, int(days)))
        with begin(engine) as connection:
            if require_reader is not None:
                require_reader(connection, project_id)
            else:
                require_actor(connection, project_id, actor_for(None), "entitlement_manage")
            outcomes = outcome_table_report(connection, project_id, days=days, repo=repo)
            shadow = shadow_summary(connection, project_id, days=days)
        return {"project_id": project_id, "days": days, "outcomes": outcomes, "shadow": shadow}

    @router.put("/v1/setup/budget", response_model=SetupView, response_model_by_alias=True)
    @permit(P.BUDGET_MANAGE, scope=Scope.project(body="project_id"))
    def put_budget(body: BudgetBody, request: Request) -> dict[str, Any]:
        """The monthly cap — the same setting Govern edits, through this same write. Govern
        sends `via: govern` and an `If-Match`; a stale edit is refused with 412."""
        from boss_engine.services.budget import policy_version

        from ..govern_guard import govern_actor, require_fresh

        # The monthly cap is a Govern write wherever it is made: the signed-in actor wins.
        actor = govern_actor(body.actor, principal())
        with begin(engine) as connection:
            require_actor(connection, body.project_id, actor, "budget_manage")
            require_fresh(request, *policy_version(connection, body.project_id))
            try:
                setup_actions.set_budget(connection, get_settings(), body.project_id,
                                         body.monthly_cap_usd, actor=actor,
                                         via=body.via or "repo_and_models")
            except setup_actions.SetupActionError as error:
                fail(error)
        return fresh_view(body.project_id)

    @router.post("/v1/setup/try", response_model=SetupView, response_model_by_alias=True)
    @permit(P.WORKFLOW_RUN_START, scope=Scope.project(body="project_id"))
    def post_try(body: TryBody) -> dict[str, Any]:
        """Try it: one sentence becomes a governed build on the default repository and a PR."""
        actor = actor_for(body.actor)
        if setup_actions.first_press(body.project_id, body.idempotency_key):
            with begin(engine) as connection:
                require_actor(connection, body.project_id, actor, "workflow_execute")
                try:
                    setup_actions.start_try(connection, get_settings(), body.project_id,
                                            body.directive, actor=actor,
                                            idempotency_key=body.idempotency_key or "")
                except setup_actions.SetupActionError as error:
                    fail(error)
        return fresh_view(body.project_id)

    return router
