from __future__ import annotations

from functools import lru_cache
from typing import Any, Callable, Mapping, Optional

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class WorkerSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    database_url: str = "postgresql+psycopg://boss:boss@localhost:5432/boss"
    control_plane_url: str = Field(
        default="http://127.0.0.1:8000", alias="BOSS_CONTROL_PLANE_URL"
    )
    api_key: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("BOSS_WORKER_API_KEY", "BOSS_API_KEY")
    )
    worker_id: str = Field(default="worker-local", alias="BOSS_WORKER_ID")
    org_id: str = Field(default="org_boss", alias="BOSS_DEFAULT_ORG_ID")
    # BOSSAPP-1536: short-lived, rotating vault-backed worker credentials replace static
    # BOSS_WORKER_API_KEY in .env. Falls back to legacy api_key only when vault signing
    # material is not configured or ephemeral credentials are explicitly disabled.
    use_ephemeral_credentials: bool = Field(
        default=True, alias="BOSS_WORKER_EPHEMERAL_CREDENTIALS"
    )
    worker_credential_ttl_seconds: int = Field(
        default=3600, alias="BOSS_WORKER_CREDENTIAL_TTL_SECONDS"
    )
    # HOW LONG AN IDLE WORKER SLEEPS between polls when the API does NOT hold the request
    # (an older API, or BOSS_WORKER_LONG_POLL=false). With the long-poll (P9a-5, the default)
    # the API holds /v1/worker/poll up to `long_poll_wait_ms` and a queued job is claimed within
    # milliseconds; this interval is then only the cadence of the worker's own ticks.
    poll_interval_seconds: int = Field(default=15, alias="BOSS_POLL_INTERVAL_SECONDS")
    long_poll: bool = Field(default=True, alias="BOSS_WORKER_LONG_POLL")
    long_poll_wait_ms: int = Field(default=15000, alias="BOSS_WORKER_LONG_POLL_WAIT_MS")
    # Long enough that a single durable step (a meeting phase / agent plan that can
    # run a minute+ without heart-beating) keeps its lease, while still bounding
    # crash recovery. A crashed worker's 'running' job is reclaimed after this.
    lease_ttl_seconds: int = Field(default=300, alias="BOSS_LEASE_TTL_SECONDS")
    # Ceiling on how long ONE job may hold its lease. The heartbeat proves the worker is
    # alive, not that the job is progressing, so without this a hung stage renews forever
    # and the run never gets reclaimed. Past this the worker stops renewing and the job is
    # reclaimed within one lease TTL. Default 90 min > the longest legitimate pipeline.
    job_max_runtime_seconds: int = Field(
        default=5400, alias="BOSS_JOB_MAX_RUNTIME_SECONDS")
    github_token: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("BOSS_GITHUB_TOKEN", "GITHUB_TOKEN")
    )
    openai_api_key: Optional[str] = Field(default=None, alias="OPENAI_API_KEY")
    # HOW MANY JOBS THIS WORKER LEASES AT ONCE (stability spec §4b.2). One loop could only ever
    # run one build. `auto` asks the control plane's admission for "Builds at once" (derived
    # from this machine's memory and cores); every lease is still admitted against free
    # memory, so an extra slot that finds no room simply waits. A number pins it.
    worker_slots: str = Field(default="auto", alias="BOSS_WORKER_SLOTS")


def build_worker_credential_provider(
    settings: Optional[WorkerSettings] = None,
    *,
    signing_key: Optional[bytes] = None,
    db_factory: Optional[Callable[[], Any]] = None,
    clock: Optional[Callable[[], Any]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[Any]:
    """Build a ``RotatingWorkerCredential`` when vault signing material is available.

    Returns ``None`` when ephemeral credentials are disabled or no signing key is configured
    (allowing legacy static ``BOSS_WORKER_API_KEY`` fallback during migration).
    """
    cfg = settings or get_worker_settings()
    if not getattr(cfg, "use_ephemeral_credentials", True):
        return None
    from boss_engine.services.worker_credentials import (
        RotatingWorkerCredential,
        signing_key_available,
    )

    if not signing_key_available(signing_key=signing_key, environ=environ):
        return None
    return RotatingWorkerCredential(
        worker_id=cfg.worker_id,
        org_id=getattr(cfg, "org_id", "org_boss") or "org_boss",
        ttl_seconds=getattr(cfg, "worker_credential_ttl_seconds", 3600),
        signing_key=signing_key,
        db_factory=db_factory,
        clock=clock,
        environ=environ,
    )


def resolve_worker_auth_headers(
    settings: Optional[WorkerSettings] = None,
    *,
    credential_provider: Optional[Any] = None,
    signing_key: Optional[bytes] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """Resolve Authorization headers for a worker request, preferring rotating credentials."""
    if credential_provider is not None:
        return credential_provider.headers()
    cfg = settings or get_worker_settings()
    provider = build_worker_credential_provider(
        cfg, signing_key=signing_key, environ=environ
    )
    if provider is not None:
        return provider.headers()
    api_key = (getattr(cfg, "api_key", None) or "").strip()
    if api_key:
        return {"Authorization": f"Bearer {api_key}"}
    return {}


@lru_cache(maxsize=1)
def get_worker_settings() -> WorkerSettings:
    return WorkerSettings()
