"""Setup: the frozen API contract (mirrors apps/web/lib/setup-types.ts).

`SetupView` is what every Setup endpoint returns. The request bodies are typed so the
MCP surface and OpenAPI describe them; every credential field is write-only.
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

Tone = Literal["green", "amber", "red", "grey", "busy"]


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")


class Pill(_Open):
    state: str
    tone: Tone
    label: str
    tip: str
    action: Optional[Literal["connect", "test", "replace", "sign_in", "fix_link", "budget",
                             "default_model"]] = None
    fix_url: Optional[str] = None


class CheckResult(_Open):
    ok: Optional[bool] = None
    state: str
    at: Optional[str] = None


class RepositoryChecks(_Open):
    read: CheckResult
    write: CheckResult
    pull_requests: CheckResult


class RepositoryConnection(_Open):
    id: str
    auth: Literal["token", "app"]
    account_login: Optional[str] = None
    expires_at: Optional[str] = None
    source: Literal["connected", "install"]
    #: Whether builds can use this token (they read the org's vault token): {ok, message, next}.
    builds: Optional[dict[str, Any]] = None


class RepositoryEntry(_Open):
    binding_id: Optional[str] = None
    full_name: str
    default: bool
    private: Optional[bool] = None
    default_branch: Optional[str] = None
    checks: RepositoryChecks
    pill: Pill
    checked_at: Optional[str] = None


class RepositorySection(_Open):
    connection: Optional[RepositoryConnection] = None
    repos: list[RepositoryEntry]


class ModelEntry(_Open):
    source_id: str
    provider: str
    label: str
    kind: Literal["subscription", "metered", "local"]
    model: Optional[str] = None
    used_for: list[str]
    pill: Pill
    checked_at: Optional[str] = None
    source: Literal["connected", "install"]
    retry_at: Optional[str] = None
    # Claude Code only: {kind: long_lived_token | cli_login, label, expires_at}. Never a secret.
    credential: Optional[dict[str, Any]] = None
    # Setup's write check (engine_policy.summary): {state: checking | ok | unproven |
    # cannot_write | not_checked, label, tone, tip, checked_at, writer_mode}.
    write_check: Optional[dict[str, Any]] = None


class Detected(_Open):
    provider: str
    label: str
    kind: Literal["subscription", "local"]
    # A subscription: signed in inside BOSS, needs the in-BOSS sign-in, or not in this image.
    found: Literal["signed_in", "needs_sign_in", "not_on_server", "found"]
    base_url: Optional[str] = None
    # A Claude token the retired setup-token import stored (never a sign-in), with its removal.
    legacy_token: Optional[bool] = None
    fix: Optional[str] = None


class CatalogueEntry(_Open):
    provider: str
    label: str
    kind: Literal["subscription", "api_key", "local"]
    key_url: Optional[str] = None
    example_model: Optional[str] = None
    # OpenRouter: the model is optional; empty means the provider's own routing (default_model).
    model_optional: Optional[bool] = None
    default_model: Optional[str] = None
    # Local › Ollama: where this BOSS looks when the URL is left empty (OLLAMA_BASE_URL).
    example_base_url: Optional[str] = None
    fields: list[Literal["api_key", "token", "file", "base_url", "model"]]
    command: Optional[str] = None


class JobChoice(_Open):
    engine: str
    model: Optional[str] = None


class JobResolved(_Open):
    engine: str
    model: Optional[str] = None
    label: str
    why: str


class JobOption(_Open):
    engine: str
    model: Optional[str] = None
    label: str
    metered: bool


class Job(_Open):
    job: Literal["build", "review", "chat", "decisions", "hard", "routine"]
    label: str
    more: bool
    choice: Optional[JobChoice] = None
    resolved: Optional[JobResolved] = None
    metered: bool
    options: list[JobOption]


class Budget(_Open):
    period: Literal["month", "day"]
    spent_usd: float
    cap_usd: float
    state: Literal["ok", "near", "spent"]
    resets_at: str


class TryRun(_Open):
    run_id: str
    status: str
    pr_url: Optional[str] = None
    pr_number: Optional[int] = None


class TrySection(_Open):
    workflow_key: str
    last_run: Optional[TryRun] = None


class Verdict(_Open):
    label: str
    tone: Tone
    tip: str


class Secrets(_Open):
    backend: str
    needs_consent: bool


class SetupView(_Open):
    project_id: str
    ready: bool
    next: Optional[Literal["repository", "model", "try"]] = None
    verdict: Verdict
    problems: int
    secrets: Secrets
    repository: RepositorySection
    models: list[ModelEntry]
    detected: list[Detected]
    catalogue: list[CatalogueEntry]
    held_proofs: list[dict[str, Any]] = Field(default_factory=list)
    jobs: list[Job]
    budget: Budget
    # `try` is a Python keyword.
    try_: TrySection = Field(alias="try")
    build_database: Optional[dict[str, Any]] = None
    #: Installed coding adapters and whether skills and MCP config are delivered (BOSSAPP-852).
    harness_adapters: list[dict[str, Any]] = Field(default_factory=list)
    #: Whose models these are (org_models.view): the org's, its model home, this project's pins.
    models_scope: Optional[dict[str, Any]] = None
    claude_credential: Optional[dict[str, Any]] = None

    model_config = ConfigDict(extra="allow", populate_by_name=True)


# ── Requests ──────────────────────────────────────────────────────────────────────────────────

class _Body(BaseModel):
    model_config = ConfigDict(extra="ignore")

    project_id: str
    actor: Optional[str] = None


class ReleaseHoldBody(_Body):
    """Release a held connection proof. The reason is recorded with the actor."""
    reason: str = Field(min_length=1, max_length=300)


class ChecksBody(_Body):
    target: str = "all"
    idempotency_key: Optional[str] = None


class RepositoryTokenBody(_Body):
    token: str = Field(json_schema_extra={"writeOnly": True})
    connection_id: Optional[str] = None
    accept_database_fallback: bool = False
    #: A GitHub Enterprise Server's https address the token is for (https://github.example.com);
    #: empty: the install's GitHub (BOSSAPP-1593).
    server_url: Optional[str] = Field(default=None, max_length=300)


class RepositoryAppBody(_Body):
    """Use the GitHub App connected in GitHub access (no fields beyond the project)."""


class RepositorySigninBody(_Body):
    """Use the signed-in person's own GitHub (device flow): list what they can push to."""


class RepositorySelectBody(_Body):
    connection_id: str
    full_name: str
    make_default: bool = True


class RepositoryDefaultBody(_Body):
    pass


class ModelConnectBody(_Body):
    provider: str
    kind: Literal["subscription", "api_key", "local"]
    api_key: Optional[str] = Field(default=None, json_schema_extra={"writeOnly": True})
    credential: Optional[str] = Field(default=None, json_schema_extra={"writeOnly": True})
    credential_file: Optional[str] = Field(default=None, json_schema_extra={"writeOnly": True})
    base_url: Optional[str] = None
    model: Optional[str] = None
    accept_database_fallback: bool = False
    idempotency_key: Optional[str] = None
    #: Replace: the one connection this credential replaces (never a working one with a worse).
    source_id: Optional[str] = None
    #: 'org' (the default: every project of the org) or 'project' (this project's own).
    scope: Optional[Literal["org", "project"]] = None


class SignInBody(_Body):
    """Start the provider's own login inside the BOSS server (codex | claude_code | grok).
    `fresh`: sign the CLI's current session out and start a new login even if the CLI says it
    is signed in (a refused login; BOSS also does this by itself when the source's status is
    Login expired)."""
    provider: str
    fresh: bool = False
    #: BOSSAPP-1343: sign in as an ADDITIONAL account of the provider's pool (never replaces the
    #: one already signed in). `account_label` names it; empty is "Account N".
    add_account: bool = False
    account_label: Optional[str] = Field(default=None, max_length=80)


class SignInCodeBody(_Body):
    """The code a sign-in page showed, handed to the provider's own login. Never stored."""
    code: str = Field(min_length=1, max_length=512, json_schema_extra={"writeOnly": True})


class SignInSession(BaseModel):
    """One in-container sign-in (subscription_sign_in.view): only the URL and code the CLI
    printed for the person, never anything else from its output."""
    sign_in_id: str
    provider: Literal["codex", "claude_code", "grok"]
    state: Literal["starting", "waiting", "signed_in", "failed", "expired", "cancelled"]
    verification_url: Optional[str] = None
    user_code: Optional[str] = None
    needs_code_input: bool = False
    expires_at: Optional[str] = None
    headline: str
    fix: str


class SourceModelBody(_Body):
    model: str


class JobBody(_Body):
    choice: Optional[JobChoice] = None
    #: 'org' (the default: every project of the org) or 'project' (pin this project only;
    #: with no choice, removes only the pin).
    scope: Optional[Literal["org", "project"]] = None


class ClaudeCredentialBody(_Body):
    """Which credential Claude Code runs on first: the Claude subscription or the Anthropic
    API key (claude_credential). 'org' (default: every project) or 'project'."""
    order: Literal["subscription_first", "api_key_first"]
    scope: Optional[Literal["org", "project"]] = None


class RoutingBody(_Body):
    """A change to the model routing policy (docs/product/MODEL_ROUTER.md): any subset of
    mode, tiers, floors, floor_preset, headroom, thresholds, budget, escalation,
    allowed_sources, classifier, weekly_allowance_usd. `version` is the one the edit read."""
    policy: dict[str, Any]
    version: Optional[int] = None


class BudgetBody(_Body):
    monthly_cap_usd: float
    #: Which screen wrote it, for the `budget.monthly_cap_set` record: Setup's row or Govern.
    via: Optional[str] = None


class TryBody(_Body):
    directive: str
    idempotency_key: Optional[str] = None


class DecisionKeyBody(_Body):
    api_key: str = Field(json_schema_extra={"writeOnly": True})
    accept_database_fallback: bool = False


def dump(view: dict[str, Any]) -> dict[str, Any]:
    """Validate a view against the contract and hand it back unchanged in shape."""
    SetupView.model_validate(view)
    return view
