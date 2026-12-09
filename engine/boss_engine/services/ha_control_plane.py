"""High-Availability Control Plane Coordination & Budget-Aware Autoscaling (BOSSAPP-1524).

Implements the core multi-replica HA control-plane primitives described in
``docs/design/HA_CONTROL_PLANE.md``:

1. **Leader Election & Advisory-Lock Fencing (``LeaderElector``)**:
   PostgreSQL advisory-lock / lease-fenced singleton coordination with TTL,
   heartbeat renewal, self-fencing detection, and strictly monotonic fencing
   tokens so multiple API replicas and workers never double-execute singleton
   loops (schedule ticks, retention sweeps, backup scheduler) and fail over
   cleanly within TTL on pod kill.

2. **Budget-Governor-Wins Autoscaling (``compute_worker_scaling_decision``)**:
   Computes desired worker replicas per queue depth AND per pinned code-version
   pool (tying directly to ``BOSSAPP-1518`` run code pinning), with the hard
   invariant that **the budget governor ALWAYS wins over the autoscaler**:
   when org/project budget is in ``red``/exhausted or a concurrency ceiling is
   hit, desired replicas are deterministically clamped regardless of queue
   depth, with an explicit audit reason.

3. **HA Profile Validator (``validate_ha_readiness``)**:
   Verifies single-instance assumptions are eliminated before starting in the
   ``ha`` deployment profile (``api_replicas >= 2``, external Postgres, shared
   Redis or direct Postgres LISTEN/NOTIFY pubsub without PgBouncer transaction
   pooling, shared keyring/sessions with ``BOSS_MASTER_KEY_AUTOCREATE=0``,
   readiness/liveness probes, unique worker IDs, and valid lease/self-fence
   timings).

4. **Chaos / Kill-Replica Failover Simulator (``simulate_replica_failover``)**:
   Deterministic multi-replica simulation where Replica A claims and advances
   runs, is SIGKILLed mid-build, and Replica B detects lease expiry, acquires
   leadership with a strictly higher fencing token, reclaims runs from their
   exact last checkpoint, fences zombie writes, and finishes with **0 dropped
   runs, 0 duplicate receipts, and 0 duplicate budget reservations**.
"""

from __future__ import annotations

import hashlib
import math
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Optional, Sequence, TypeVar
from urllib.parse import urlparse

from sqlalchemy import text
from sqlalchemy.engine import Connection

T = TypeVar("T")

#: Standard HA singleton tick families (HA_CONTROL_PLANE.md §3.3).
SINGLETON_TICK_FAMILIES: frozenset[str] = frozenset(
    {
        "schedule_ticks",
        "retention_sweeps",
        "backup_scheduler",
        "workflow_safety_sweep",
        "shepherd",
        "storage_watch",
        "skill_sync",
        "cli_login_refresh",
        "health_sweep",
        "system_doctor",
    }
)

#: Budget states that force the autoscaler to clamp worker scaling to zero.
HARD_STOP_BUDGET_STATES: frozenset[str] = frozenset(
    {"red", "exhausted", "hard_cap", "frozen"}
)

#: Budget states that forbid scale-up beyond current replicas.
THROTTLE_BUDGET_STATES: frozenset[str] = frozenset({"orange"})

#: Keyring providers safe for multi-replica HA deployments.
SHARED_KEYRING_PROVIDERS: frozenset[str] = frozenset(
    {
        "k8s_secret",
        "kubernetes_secret",
        "mounted_shared_secret",
        "vault_transit",
        "aws_kms",
        "gcp_kms",
        "azure_keyvault",
        "hsm",
    }
)

#: Local-only hostnames disallowed for external HA dependencies.
_LOCAL_HOSTS: frozenset[str] = frozenset(
    {"", "localhost", "127.0.0.1", "::1", "0.0.0.0", "db", "postgres", "redis"}
)

#: Hardcoded single-host worker IDs forbidden when running multiple workers.
_HARDCODED_WORKER_IDS: frozenset[str] = frozenset(
    {"community-worker-1", "worker-local", "default-worker"}
)

#: DDL for durable Postgres scheduler leases (used only when Postgres backend is invoked).
_SCHEDULER_LEASES_DDL = """
CREATE TABLE IF NOT EXISTS ha_scheduler_leases (
  family TEXT PRIMARY KEY,
  holder_id TEXT NOT NULL,
  fencing_token BIGINT NOT NULL DEFAULT 1,
  acquired_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at TIMESTAMPTZ NOT NULL
)
"""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def advisory_lock_key_for_family(family: str) -> int:
    """Deterministic signed 64-bit PostgreSQL advisory lock key for a lease family."""
    normalized = (family or "default").strip().lower()
    digest = hashlib.sha256(f"boss.ha.leader.{normalized}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


# ==============================================================================
# 1. Leader Election & Advisory-Lock Fencing
# ==============================================================================


class StaleLeaderError(RuntimeError):
    """Raised when a replica attempts fenced work after losing its leadership lease."""

    def __init__(
        self,
        family: str,
        holder_id: str,
        fencing_token: int,
        reason: str = "lease lost or superseded by higher fencing token",
    ) -> None:
        self.family = family
        self.holder_id = holder_id
        self.fencing_token = fencing_token
        self.reason = reason
        super().__init__(
            f"stale leader rejected for family={family!r} holder={holder_id!r} "
            f"fencing_token={fencing_token}: {reason}"
        )


@dataclass(frozen=True)
class LeadershipLease:
    """A time-bounded, token-fenced leadership grant for one singleton tick family."""

    family: str
    holder_id: str
    fencing_token: int
    acquired_at: datetime
    last_heartbeat_at: datetime
    expires_at: datetime
    advisory_lock_key: int

    def is_expired(self, now: datetime) -> bool:
        return _as_utc(now) >= _as_utc(self.expires_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "family": self.family,
            "holder_id": self.holder_id,
            "fencing_token": self.fencing_token,
            "acquired_at": _as_utc(self.acquired_at).isoformat(),
            "last_heartbeat_at": _as_utc(self.last_heartbeat_at).isoformat(),
            "expires_at": _as_utc(self.expires_at).isoformat(),
            "advisory_lock_key": self.advisory_lock_key,
        }


@dataclass
class _InMemoryFamilyRecord:
    holder_id: Optional[str]
    fencing_token: int
    acquired_at: Optional[datetime]
    last_heartbeat_at: Optional[datetime]
    expires_at: Optional[datetime]


class InMemoryLeaseBackend:
    """Thread-safe in-memory lease store with strict monotonic fencing tokens.

    Preserves the highest fencing token ever issued per family even after release
    or expiry so tokens can never regress or be reused.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, _InMemoryFamilyRecord] = {}

    def acquire(
        self, family: str, holder_id: str, now: datetime, ttl: timedelta
    ) -> Optional[LeadershipLease]:
        now_utc = _as_utc(now)
        exp = now_utc + ttl
        lock_key = advisory_lock_key_for_family(family)
        with self._lock:
            rec = self._records.get(family)
            if rec is None:
                token = 1
                self._records[family] = _InMemoryFamilyRecord(
                    holder_id=holder_id,
                    fencing_token=token,
                    acquired_at=now_utc,
                    last_heartbeat_at=now_utc,
                    expires_at=exp,
                )
                return LeadershipLease(
                    family=family,
                    holder_id=holder_id,
                    fencing_token=token,
                    acquired_at=now_utc,
                    last_heartbeat_at=now_utc,
                    expires_at=exp,
                    advisory_lock_key=lock_key,
                )

            active = (
                rec.holder_id is not None
                and rec.expires_at is not None
                and now_utc < _as_utc(rec.expires_at)
            )
            if active and rec.holder_id == holder_id:
                # Already the live leader: renew in place with the same token.
                rec.last_heartbeat_at = now_utc
                rec.expires_at = exp
                return LeadershipLease(
                    family=family,
                    holder_id=holder_id,
                    fencing_token=rec.fencing_token,
                    acquired_at=rec.acquired_at or now_utc,
                    last_heartbeat_at=now_utc,
                    expires_at=exp,
                    advisory_lock_key=lock_key,
                )

            if active and rec.holder_id != holder_id:
                return None

            # Released or expired: strictly increment monotonic fencing token.
            next_token = rec.fencing_token + 1
            self._records[family] = _InMemoryFamilyRecord(
                holder_id=holder_id,
                fencing_token=next_token,
                acquired_at=now_utc,
                last_heartbeat_at=now_utc,
                expires_at=exp,
            )
            return LeadershipLease(
                family=family,
                holder_id=holder_id,
                fencing_token=next_token,
                acquired_at=now_utc,
                last_heartbeat_at=now_utc,
                expires_at=exp,
                advisory_lock_key=lock_key,
            )

    def renew(
        self,
        family: str,
        holder_id: str,
        fencing_token: int,
        now: datetime,
        ttl: timedelta,
    ) -> Optional[LeadershipLease]:
        now_utc = _as_utc(now)
        exp = now_utc + ttl
        lock_key = advisory_lock_key_for_family(family)
        with self._lock:
            rec = self._records.get(family)
            if rec is None:
                return None
            if rec.holder_id != holder_id or rec.fencing_token != fencing_token:
                return None
            if rec.expires_at is None or now_utc >= _as_utc(rec.expires_at):
                # Lease already expired before renewal arrived; must re-acquire
                # with a new monotonic token rather than silently reviving.
                return None
            rec.last_heartbeat_at = now_utc
            rec.expires_at = exp
            return LeadershipLease(
                family=family,
                holder_id=holder_id,
                fencing_token=rec.fencing_token,
                acquired_at=rec.acquired_at or now_utc,
                last_heartbeat_at=now_utc,
                expires_at=exp,
                advisory_lock_key=lock_key,
            )

    def release(self, family: str, holder_id: str, fencing_token: int) -> bool:
        with self._lock:
            rec = self._records.get(family)
            if rec is None:
                return False
            if rec.holder_id != holder_id or rec.fencing_token != fencing_token:
                return False
            rec.holder_id = None
            rec.expires_at = None
            return True

    def current(self, family: str, now: datetime) -> Optional[LeadershipLease]:
        now_utc = _as_utc(now)
        lock_key = advisory_lock_key_for_family(family)
        with self._lock:
            rec = self._records.get(family)
            if (
                rec is None
                or rec.holder_id is None
                or rec.expires_at is None
                or now_utc >= _as_utc(rec.expires_at)
            ):
                return None
            return LeadershipLease(
                family=family,
                holder_id=rec.holder_id,
                fencing_token=rec.fencing_token,
                acquired_at=rec.acquired_at or now_utc,
                last_heartbeat_at=rec.last_heartbeat_at or now_utc,
                expires_at=rec.expires_at,
                advisory_lock_key=lock_key,
            )


class PostgresLeaseBackend:
    """PostgreSQL transaction-scoped advisory-lock + fenced lease-row backend.

    Uses ``pg_try_advisory_xact_lock`` (pooler-safe, automatically released at
    transaction end) to serialize lease transitions per family, and stores the
    monotonic ``fencing_token`` in ``ha_scheduler_leases``.
    """

    def __init__(self, connection: Connection) -> None:
        self.connection = connection

    def ensure_table(self) -> None:
        """The owner's migration applies the table (db.SERVICE_SCHEMAS); this runs its DDL only
        when it is really missing (a database the boot never migrated)."""
        from ..db import ensure_service_schema

        ensure_service_schema(self.connection, _SCHEDULER_LEASES_DDL)

    def _try_advisory_lock(self, family: str) -> tuple[bool, int]:
        lock_key = advisory_lock_key_for_family(family)
        got = self.connection.execute(
            text("SELECT pg_try_advisory_xact_lock(:key)"),
            {"key": lock_key},
        ).scalar()
        return bool(got), lock_key

    def acquire(
        self, family: str, holder_id: str, now: datetime, ttl: timedelta
    ) -> Optional[LeadershipLease]:
        got, lock_key = self._try_advisory_lock(family)
        if not got:
            return None
        now_utc = _as_utc(now)
        exp = now_utc + ttl
        row = self.connection.execute(
            text(
                "INSERT INTO ha_scheduler_leases "
                "  (family, holder_id, fencing_token, acquired_at, last_heartbeat_at, expires_at) "
                "VALUES (:family, :holder_id, 1, :now, :now, :exp) "
                "ON CONFLICT (family) DO UPDATE SET "
                "  holder_id = EXCLUDED.holder_id, "
                "  fencing_token = CASE "
                "    WHEN ha_scheduler_leases.holder_id = EXCLUDED.holder_id "
                "     AND ha_scheduler_leases.expires_at > :now "
                "    THEN ha_scheduler_leases.fencing_token "
                "    ELSE ha_scheduler_leases.fencing_token + 1 "
                "  END, "
                "  acquired_at = CASE "
                "    WHEN ha_scheduler_leases.holder_id = EXCLUDED.holder_id "
                "     AND ha_scheduler_leases.expires_at > :now "
                "    THEN ha_scheduler_leases.acquired_at "
                "    ELSE :now "
                "  END, "
                "  last_heartbeat_at = :now, "
                "  expires_at = EXCLUDED.expires_at "
                "WHERE ha_scheduler_leases.holder_id = EXCLUDED.holder_id "
                "   OR ha_scheduler_leases.expires_at <= :now "
                "RETURNING family, holder_id, fencing_token, acquired_at, "
                "          last_heartbeat_at, expires_at"
            ),
            {"family": family, "holder_id": holder_id, "now": now_utc, "exp": exp},
        ).mappings().first()
        if not row or row["holder_id"] != holder_id:
            return None
        return LeadershipLease(
            family=str(row["family"]),
            holder_id=str(row["holder_id"]),
            fencing_token=int(row["fencing_token"]),
            acquired_at=_as_utc(row["acquired_at"]),
            last_heartbeat_at=_as_utc(row["last_heartbeat_at"]),
            expires_at=_as_utc(row["expires_at"]),
            advisory_lock_key=lock_key,
        )

    def renew(
        self,
        family: str,
        holder_id: str,
        fencing_token: int,
        now: datetime,
        ttl: timedelta,
    ) -> Optional[LeadershipLease]:
        got, lock_key = self._try_advisory_lock(family)
        if not got:
            return None
        now_utc = _as_utc(now)
        exp = now_utc + ttl
        row = self.connection.execute(
            text(
                "UPDATE ha_scheduler_leases "
                "SET last_heartbeat_at = :now, expires_at = :exp "
                "WHERE family = :family "
                "  AND holder_id = :holder_id "
                "  AND fencing_token = :token "
                "  AND expires_at > :now "
                "RETURNING family, holder_id, fencing_token, acquired_at, "
                "          last_heartbeat_at, expires_at"
            ),
            {
                "family": family,
                "holder_id": holder_id,
                "token": fencing_token,
                "now": now_utc,
                "exp": exp,
            },
        ).mappings().first()
        if not row:
            return None
        return LeadershipLease(
            family=str(row["family"]),
            holder_id=str(row["holder_id"]),
            fencing_token=int(row["fencing_token"]),
            acquired_at=_as_utc(row["acquired_at"]),
            last_heartbeat_at=_as_utc(row["last_heartbeat_at"]),
            expires_at=_as_utc(row["expires_at"]),
            advisory_lock_key=lock_key,
        )

    def release(self, family: str, holder_id: str, fencing_token: int) -> bool:
        got, _ = self._try_advisory_lock(family)
        if not got:
            return False
        res = self.connection.execute(
            text(
                "UPDATE ha_scheduler_leases "
                "SET expires_at = now() - interval '1 second' "
                "WHERE family = :family "
                "  AND holder_id = :holder_id "
                "  AND fencing_token = :token"
            ),
            {"family": family, "holder_id": holder_id, "token": fencing_token},
        )
        return bool((res.rowcount or 0) > 0)

    def current(self, family: str, now: datetime) -> Optional[LeadershipLease]:
        now_utc = _as_utc(now)
        lock_key = advisory_lock_key_for_family(family)
        row = self.connection.execute(
            text(
                "SELECT family, holder_id, fencing_token, acquired_at, "
                "       last_heartbeat_at, expires_at "
                "FROM ha_scheduler_leases "
                "WHERE family = :family AND expires_at > :now"
            ),
            {"family": family, "now": now_utc},
        ).mappings().first()
        if not row:
            return None
        return LeadershipLease(
            family=str(row["family"]),
            holder_id=str(row["holder_id"]),
            fencing_token=int(row["fencing_token"]),
            acquired_at=_as_utc(row["acquired_at"]),
            last_heartbeat_at=_as_utc(row["last_heartbeat_at"]),
            expires_at=_as_utc(row["expires_at"]),
            advisory_lock_key=lock_key,
        )


class LeaderElector:
    """Lease-fenced leader election for HA singleton control-plane loops.

    Guarantees:
    - At most one active leader per ``family`` at any instant.
    - Monotonically increasing ``fencing_token`` across leadership handoffs.
    - Clean failover within ``ttl_seconds`` on pod death.
    - Stale leaders are refused on renewal, release, and fenced execution.
    """

    def __init__(
        self,
        *,
        ttl_seconds: int = 30,
        heartbeat_interval_seconds: int = 10,
        self_fence_after_seconds: Optional[int] = None,
        backend: Optional[Any] = None,
        connection: Optional[Connection] = None,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if heartbeat_interval_seconds <= 0 or heartbeat_interval_seconds >= ttl_seconds:
            raise ValueError(
                "heartbeat_interval_seconds must be > 0 and strictly < ttl_seconds"
            )
        self.ttl_seconds = int(ttl_seconds)
        self.heartbeat_interval_seconds = int(heartbeat_interval_seconds)
        self.self_fence_after_seconds = (
            int(self_fence_after_seconds)
            if self_fence_after_seconds is not None
            else max(1, min(self.ttl_seconds, 30))
        )
        self.clock = clock
        if backend is not None:
            self.backend = backend
        elif connection is not None:
            self.backend = PostgresLeaseBackend(connection)
        else:
            self.backend = InMemoryLeaseBackend()

    @staticmethod
    def advisory_lock_key(family: str) -> int:
        return advisory_lock_key_for_family(family)

    def acquire(
        self,
        holder_id: str,
        family: str = "default",
        *,
        now: Optional[datetime] = None,
    ) -> Optional[LeadershipLease]:
        """Attempt to acquire (or renew if already owner) leadership for ``family``."""
        if not holder_id or not holder_id.strip():
            raise ValueError("holder_id must be non-empty")
        ts = _as_utc(now or self.clock())
        return self.backend.acquire(
            family.strip(),
            holder_id.strip(),
            ts,
            timedelta(seconds=self.ttl_seconds),
        )

    def renew(
        self,
        lease: LeadershipLease,
        *,
        now: Optional[datetime] = None,
    ) -> Optional[LeadershipLease]:
        """Renew an existing lease if ``holder_id`` and ``fencing_token`` are still current."""
        ts = _as_utc(now or self.clock())
        return self.backend.renew(
            lease.family,
            lease.holder_id,
            lease.fencing_token,
            ts,
            timedelta(seconds=self.ttl_seconds),
        )

    def release(self, lease: LeadershipLease) -> bool:
        """Voluntarily release leadership if still owned by this holder and fencing token."""
        return bool(
            self.backend.release(lease.family, lease.holder_id, lease.fencing_token)
        )

    def current_leader(
        self,
        family: str = "default",
        *,
        now: Optional[datetime] = None,
    ) -> Optional[LeadershipLease]:
        ts = _as_utc(now or self.clock())
        return self.backend.current(family.strip(), ts)

    def verify_fence(
        self,
        family: str,
        holder_id: str,
        fencing_token: int,
        *,
        now: Optional[datetime] = None,
    ) -> bool:
        """Return True iff ``(holder_id, fencing_token)`` is the active, unexpired leader."""
        active = self.current_leader(family, now=now)
        if active is None:
            return False
        return (
            active.holder_id == holder_id
            and active.fencing_token == fencing_token
        )

    def is_self_fenced(
        self,
        lease: LeadershipLease,
        *,
        now: Optional[datetime] = None,
    ) -> bool:
        """True if the replica failed to renew within ``self_fence_after_seconds``."""
        ts = _as_utc(now or self.clock())
        elapsed = (ts - _as_utc(lease.last_heartbeat_at)).total_seconds()
        return elapsed >= self.self_fence_after_seconds

    def execute_fenced(
        self,
        lease: LeadershipLease,
        fn: Callable[[LeadershipLease], T],
        *,
        now: Optional[datetime] = None,
    ) -> T:
        """Execute a singleton tick callback ONLY if ``lease`` is still the fenced leader.

        Raises ``StaleLeaderError`` if the lease expired, was self-fenced, or
        was superseded by a higher fencing token.
        """
        ts = _as_utc(now or self.clock())
        if self.is_self_fenced(lease, now=ts):
            raise StaleLeaderError(
                lease.family,
                lease.holder_id,
                lease.fencing_token,
                reason=(
                    f"self-fenced after {self.self_fence_after_seconds}s "
                    "without heartbeat renewal"
                ),
            )
        if not self.verify_fence(
            lease.family, lease.holder_id, lease.fencing_token, now=ts
        ):
            raise StaleLeaderError(
                lease.family,
                lease.holder_id,
                lease.fencing_token,
            )
        return fn(lease)


# ==============================================================================
# 2. Budget-Governor-Wins Worker Autoscaling (Queue Depth + Per-Version Pools)
# ==============================================================================


@dataclass(frozen=True)
class BudgetGovernorState:
    """Snapshot of the budget governor's current state for scaling enforcement."""

    budget_state: str = "green"
    remaining_usd_micros: Optional[int] = None
    concurrency_ceiling: Optional[int] = None
    allow_scale_up: bool = True
    orange_max_replicas: Optional[int] = None
    policy_reason: Optional[str] = None

    def normalized_state(self) -> str:
        return (self.budget_state or "unknown").strip().lower()


@dataclass(frozen=True)
class VersionPoolDemand:
    """Queue and in-flight run demand for one pinned BOSS code version (BOSSAPP-1518)."""

    code_version: str
    queue_depth: int = 0
    inflight_runs: int = 0
    current_replicas: int = 0
    is_current_version: bool = False


@dataclass(frozen=True)
class VersionPoolScaling:
    """Computed scaling target for a single pinned BOSS code-version worker pool."""

    code_version: str
    queue_depth: int
    inflight_runs: int
    current_replicas: int
    raw_desired_replicas: int
    desired_replicas: int
    clamped: bool
    drain_eligible: bool
    is_current_version: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WorkerScalingDecision:
    """Deterministic, auditable worker autoscaling decision.

    Invariants:
    - Budget governor ALWAYS wins over queue-driven scaling.
    - ``sum(pool.desired_replicas for pool in version_pools.values()) <= desired_replicas``.
    """

    desired_replicas: int
    raw_desired_replicas: int
    current_replicas: int
    queue_depth: int
    action: str
    budget_governor_clamped: bool
    budget_state: str
    effective_ceiling: int
    audit_reason: str
    version_pools: dict[str, VersionPoolScaling] = field(default_factory=dict)
    invariants_verified: dict[str, bool] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "desired_replicas": self.desired_replicas,
            "raw_desired_replicas": self.raw_desired_replicas,
            "current_replicas": self.current_replicas,
            "queue_depth": self.queue_depth,
            "action": self.action,
            "budget_governor_clamped": self.budget_governor_clamped,
            "budget_state": self.budget_state,
            "effective_ceiling": self.effective_ceiling,
            "audit_reason": self.audit_reason,
            "version_pools": {
                k: v.to_dict() for k, v in self.version_pools.items()
            },
            "invariants_verified": dict(self.invariants_verified),
        }


def compute_worker_scaling_decision(
    *,
    queue_depth: int = 0,
    current_replicas: int = 1,
    min_replicas: int = 1,
    max_replicas: int = 16,
    target_jobs_per_worker: int = 5,
    budget: Optional[BudgetGovernorState] = None,
    budget_state: Optional[str] = None,
    remaining_usd_micros: Optional[int] = None,
    concurrency_ceiling: Optional[int] = None,
    allow_scale_up: bool = True,
    version_pools: Optional[Sequence[VersionPoolDemand] | Mapping[str, int]] = None,
    current_code_version: Optional[str] = None,
) -> WorkerScalingDecision:
    """Compute desired worker replicas per queue depth and per pinned code-version pool.

    **HARD INVARIANT**: The budget governor ALWAYS wins over the autoscaler.
    - If budget state is in ``red`` / ``exhausted`` / ``hard_cap`` / ``frozen``,
      OR ``remaining_usd_micros <= 0``, OR ``allow_scale_up`` is False, desired
      replicas are clamped to ``0`` (even if ``queue_depth > 0`` or
      ``min_replicas > 0``).
    - If ``concurrency_ceiling`` is set, desired replicas never exceed it.
    - If budget state is ``orange``, scale-up above ``current_replicas`` (or
      ``orange_max_replicas``) is blocked.
    - Per-code-version pools (BOSSAPP-1518) are allocated cleanly so old drained
      versions scale to ``0`` and total pool replicas never exceed the
      governor-clamped ceiling.
    """
    if target_jobs_per_worker <= 0:
        raise ValueError("target_jobs_per_worker must be positive")
    if min_replicas < 0 or max_replicas < 0:
        raise ValueError("min_replicas and max_replicas must be non-negative")
    if min_replicas > max_replicas:
        raise ValueError("min_replicas must be <= max_replicas")

    gov = budget or BudgetGovernorState(
        budget_state=budget_state or "green",
        remaining_usd_micros=remaining_usd_micros,
        concurrency_ceiling=concurrency_ceiling,
        allow_scale_up=allow_scale_up,
    )
    if budget is not None:
        # Allow explicit keyword overrides when both budget object and overrides are supplied.
        gov = BudgetGovernorState(
            budget_state=budget_state if budget_state is not None else gov.budget_state,
            remaining_usd_micros=(
                remaining_usd_micros
                if remaining_usd_micros is not None
                else gov.remaining_usd_micros
            ),
            concurrency_ceiling=(
                concurrency_ceiling
                if concurrency_ceiling is not None
                else gov.concurrency_ceiling
            ),
            allow_scale_up=gov.allow_scale_up and allow_scale_up,
            orange_max_replicas=gov.orange_max_replicas,
            policy_reason=gov.policy_reason,
        )

    state = gov.normalized_state()
    safe_current = max(0, int(current_replicas))

    # Normalize version pool demand (BOSSAPP-1518).
    normalized_pools: list[VersionPoolDemand] = []
    if isinstance(version_pools, Mapping):
        for ver, q in sorted(version_pools.items()):
            normalized_pools.append(
                VersionPoolDemand(
                    code_version=str(ver),
                    queue_depth=max(0, int(q)),
                    inflight_runs=0,
                    current_replicas=0,
                    is_current_version=(
                        current_code_version is not None
                        and str(ver) == current_code_version
                    ),
                )
            )
    elif version_pools:
        for item in version_pools:
            normalized_pools.append(
                VersionPoolDemand(
                    code_version=str(item.code_version),
                    queue_depth=max(0, int(item.queue_depth)),
                    inflight_runs=max(0, int(item.inflight_runs)),
                    current_replicas=max(0, int(item.current_replicas)),
                    is_current_version=(
                        item.is_current_version
                        or (
                            current_code_version is not None
                            and str(item.code_version) == current_code_version
                        )
                    ),
                )
            )

    pool_total_queue = sum(p.queue_depth for p in normalized_pools)
    effective_queue_depth = max(max(0, int(queue_depth)), pool_total_queue)

    # Step 1: Queue-driven raw desired replicas (per-version aware when pools provided).
    raw_pool_targets: dict[str, int] = {}
    for pool in normalized_pools:
        if pool.queue_depth > 0:
            needed = math.ceil(pool.queue_depth / target_jobs_per_worker)
        elif pool.inflight_runs > 0:
            needed = 1
        elif pool.is_current_version and min_replicas > 0:
            needed = min(1, min_replicas)
        else:
            needed = 0
        raw_pool_targets[pool.code_version] = needed

    if normalized_pools:
        queue_needed = max(
            sum(raw_pool_targets.values()),
            math.ceil(effective_queue_depth / target_jobs_per_worker)
            if effective_queue_depth > 0
            else 0,
        )
    else:
        queue_needed = (
            math.ceil(effective_queue_depth / target_jobs_per_worker)
            if effective_queue_depth > 0
            else 0
        )

    raw_desired = max(min_replicas, min(max_replicas, queue_needed))

    # Step 2: Budget Governor Enforcement — HARD INVARIANT (always wins over autoscaler).
    desired = raw_desired
    effective_ceiling = max_replicas
    clamped = False
    clamp_reasons: list[str] = []

    hard_budget_stop = (
        state in HARD_STOP_BUDGET_STATES
        or (gov.remaining_usd_micros is not None and gov.remaining_usd_micros <= 0)
        or not gov.allow_scale_up
    )

    if hard_budget_stop:
        effective_ceiling = 0
        if desired > 0 or effective_queue_depth > 0 or min_replicas > 0:
            clamped = True
        desired = 0
        detail_parts = [f"budget_state={state}"]
        if gov.remaining_usd_micros is not None and gov.remaining_usd_micros <= 0:
            detail_parts.append(f"remaining_usd_micros={gov.remaining_usd_micros}")
        if not gov.allow_scale_up:
            detail_parts.append("allow_scale_up=false")
        if gov.policy_reason:
            detail_parts.append(gov.policy_reason)
        clamp_reasons.append(
            "budget_governor_override("
            + ", ".join(detail_parts)
            + f"): clamped desired replicas from {raw_desired} to 0 "
            f"despite queue_depth={effective_queue_depth}"
        )
    else:
        if state in THROTTLE_BUDGET_STATES:
            orange_cap = (
                max(0, int(gov.orange_max_replicas))
                if gov.orange_max_replicas is not None
                else safe_current
            )
            effective_ceiling = min(effective_ceiling, orange_cap)
            if desired > orange_cap:
                clamped = True
                clamp_reasons.append(
                    f"budget_governor_throttle(budget_state={state}): "
                    f"blocked scale-up from {desired} to {orange_cap} "
                    f"despite queue_depth={effective_queue_depth}"
                )
                desired = orange_cap

        if gov.concurrency_ceiling is not None:
            conc_cap = max(0, int(gov.concurrency_ceiling))
            effective_ceiling = min(effective_ceiling, conc_cap)
            if desired > conc_cap:
                clamped = True
                clamp_reasons.append(
                    f"budget_governor_concurrency_ceiling(ceiling={conc_cap}): "
                    f"clamped desired replicas from {desired} to {conc_cap} "
                    f"despite queue_depth={effective_queue_depth}"
                )
                desired = conc_cap

    # Step 3: Allocate capped budget across per-code-version pools (BOSSAPP-1518).
    pool_decisions: dict[str, VersionPoolScaling] = {}
    if normalized_pools:
        if desired == 0:
            for pool in normalized_pools:
                raw_p = raw_pool_targets[pool.code_version]
                pool_decisions[pool.code_version] = VersionPoolScaling(
                    code_version=pool.code_version,
                    queue_depth=pool.queue_depth,
                    inflight_runs=pool.inflight_runs,
                    current_replicas=pool.current_replicas,
                    raw_desired_replicas=raw_p,
                    desired_replicas=0,
                    clamped=raw_p > 0,
                    drain_eligible=(
                        pool.queue_depth == 0
                        and pool.inflight_runs == 0
                        and not pool.is_current_version
                    ),
                    is_current_version=pool.is_current_version,
                )
        else:
            # Allocate up to `desired` deterministically:
            # 1) Pools with active work sorted by (queue+inflight desc, is_current desc, version).
            remaining_budget = desired
            allocated: dict[str, int] = {p.code_version: 0 for p in normalized_pools}
            ordered = sorted(
                normalized_pools,
                key=lambda p: (
                    -(p.queue_depth + p.inflight_runs),
                    0 if p.is_current_version else 1,
                    p.code_version,
                ),
            )
            # First pass: guarantee 1 replica to active pools until remaining_budget runs out.
            for pool in ordered:
                if remaining_budget <= 0:
                    break
                if raw_pool_targets[pool.code_version] > 0:
                    allocated[pool.code_version] = 1
                    remaining_budget -= 1
            # Second pass: satisfy additional demand up to raw_pool_targets.
            for pool in ordered:
                if remaining_budget <= 0:
                    break
                extra_needed = max(
                    0, raw_pool_targets[pool.code_version] - allocated[pool.code_version]
                )
                grant = min(extra_needed, remaining_budget)
                allocated[pool.code_version] += grant
                remaining_budget -= grant

            for pool in normalized_pools:
                raw_p = raw_pool_targets[pool.code_version]
                final_p = allocated[pool.code_version]
                pool_decisions[pool.code_version] = VersionPoolScaling(
                    code_version=pool.code_version,
                    queue_depth=pool.queue_depth,
                    inflight_runs=pool.inflight_runs,
                    current_replicas=pool.current_replicas,
                    raw_desired_replicas=raw_p,
                    desired_replicas=final_p,
                    clamped=final_p < raw_p,
                    drain_eligible=(
                        pool.queue_depth == 0
                        and pool.inflight_runs == 0
                        and not pool.is_current_version
                    ),
                    is_current_version=pool.is_current_version,
                )

    if clamped and desired == 0:
        action = "clamp_to_zero"
    elif desired > safe_current:
        action = "scale_up"
    elif desired < safe_current:
        action = "scale_down"
    else:
        action = "hold"

    if clamp_reasons:
        audit_reason = "; ".join(clamp_reasons)
    else:
        audit_reason = (
            f"queue_driven(queue_depth={effective_queue_depth}, "
            f"target_jobs_per_worker={target_jobs_per_worker}, "
            f"budget_state={state}): desired={desired} (current={safe_current})"
        )

    pool_sum = sum(p.desired_replicas for p in pool_decisions.values())
    invariants = {
        "budget_governor_wins": (
            (not hard_budget_stop or desired == 0)
            and (
                gov.concurrency_ceiling is None
                or desired <= max(0, int(gov.concurrency_ceiling))
            )
        ),
        "pool_sum_within_ceiling": pool_sum <= desired,
    }

    return WorkerScalingDecision(
        desired_replicas=desired,
        raw_desired_replicas=raw_desired,
        current_replicas=safe_current,
        queue_depth=effective_queue_depth,
        action=action,
        budget_governor_clamped=clamped,
        budget_state=state,
        effective_ceiling=effective_ceiling,
        audit_reason=audit_reason,
        version_pools=pool_decisions,
        invariants_verified=invariants,
    )


# ==============================================================================
# 3. HA Profile Validator
# ==============================================================================


@dataclass(frozen=True)
class HAClusterConfig:
    """Declarative runtime configuration validated before starting BOSS in HA mode."""

    deployment_profile: str = "ha"
    api_replicas: int = 2
    worker_replicas: int = 2
    database_url: str = ""
    pgbouncer_pool_mode: str = "none"  # none | session | transaction
    redis_url: Optional[str] = None
    pubsub_backend: str = "postgres_notify"  # postgres_notify | redis | none
    session_store: str = "postgres"  # postgres | redis | memory | local_file
    keyring_provider: str = "k8s_secret"  # k8s_secret | vault_transit | aws_kms | local_file
    master_key_autocreate: bool = False
    artifact_store_backend: str = "s3"  # s3 | gcs | azure_blob | local_disk
    readiness_probes_enabled: bool = True
    liveness_probes_enabled: bool = True
    pdb_enabled: bool = True
    rolling_update_max_unavailable: int = 0
    worker_id_template: str = "$(POD_NAME)"
    lease_ttl_seconds: int = 60
    heartbeat_interval_seconds: int = 15
    self_fence_after_seconds: int = 30
    schema_migrations_as_job: bool = True


@dataclass(frozen=True)
class HAReadinessCheck:
    """Single validation check outcome for HA profile readiness."""

    code: str
    passed: bool
    severity: str  # "error" | "warning" | "info"
    message: str
    remediation: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class HAReadinessReport:
    """Aggregated HA profile readiness result."""

    ready: bool
    profile: str
    checks: list[HAReadinessCheck]
    errors: list[str]
    warnings: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "profile": self.profile,
            "checks": [c.to_dict() for c in self.checks],
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


def _extract_host(url: Optional[str]) -> str:
    if not url:
        return ""
    parsed = urlparse(url)
    return (parsed.hostname or "").strip().lower()


def validate_ha_readiness(
    config: HAClusterConfig | Mapping[str, Any],
) -> HAReadinessReport:
    """Validate that single-instance assumptions are eliminated for HA mode.

    When ``deployment_profile != "ha"`` (e.g., ``single``), checks still run
    for visibility, and HA-only requirements downgrade to informational notices
    so laptop/single-host installs are never blocked.
    """
    if isinstance(config, Mapping):
        allowed = {f.name for f in HAClusterConfig.__dataclass_fields__.values()}
        filtered = {k: v for k, v in config.items() if k in allowed}
        cfg = HAClusterConfig(**filtered)
    else:
        cfg = config

    profile = (cfg.deployment_profile or "single").strip().lower()
    is_ha = profile == "ha"
    req_sev = "error" if is_ha else "info"
    checks: list[HAReadinessCheck] = []

    # 1. API replica count >= 2
    api_ok = cfg.api_replicas >= 2
    checks.append(
        HAReadinessCheck(
            code="ha.api_replicas",
            passed=api_ok,
            severity="info" if api_ok else req_sev,
            message=(
                f"API replicas={cfg.api_replicas} (>= 2 required for HA)."
                if api_ok
                else f"API replicas={cfg.api_replicas}; HA requires api_replicas >= 2."
            ),
            remediation="Set api.replicaCount >= 2 (recommended: 3 in values-ha.yaml).",
        )
    )

    # 2. External PostgreSQL required (not sqlite, not localhost/127.0.0.1/compose db)
    db_url = (cfg.database_url or "").strip()
    db_scheme = urlparse(db_url).scheme.lower() if db_url else ""
    db_host = _extract_host(db_url)
    pg_ok = (
        db_scheme.startswith("postgres")
        and bool(db_host)
        and db_host not in _LOCAL_HOSTS
    )
    checks.append(
        HAReadinessCheck(
            code="ha.external_postgres",
            passed=pg_ok,
            severity="info" if pg_ok else req_sev,
            message=(
                f"External PostgreSQL configured on host '{db_host}'."
                if pg_ok
                else (
                    f"DATABASE_URL must point to an external PostgreSQL host in HA mode "
                    f"(got scheme={db_scheme!r}, host={db_host!r})."
                )
            ),
            remediation="Provision managed PostgreSQL (RDS/CloudSQL/CloudNativePG) and inject DATABASE_URL via Kubernetes Secret.",
        )
    )

    # 3. PgBouncer transaction pooling incompatible with session locks / LISTEN
    pool_mode = (cfg.pgbouncer_pool_mode or "none").strip().lower()
    pool_ok = pool_mode != "transaction"
    checks.append(
        HAReadinessCheck(
            code="ha.pgbouncer_pool_mode",
            passed=pool_ok,
            severity="info" if pool_ok else req_sev,
            message=(
                f"PgBouncer pool mode '{pool_mode}' is compatible."
                if pool_ok
                else "PgBouncer transaction mode is unsupported in HA v1 (LISTEN/NOTIFY and session timeouts require direct or session pooling)."
            ),
            remediation="Use direct connections or PgBouncer session mode.",
        )
    )

    # 4. Shared pubsub configured (Redis or Postgres LISTEN/NOTIFY)
    pubsub = (cfg.pubsub_backend or "").strip().lower()
    redis_host = _extract_host(cfg.redis_url)
    if pubsub == "redis":
        pubsub_ok = bool(cfg.redis_url) and redis_host not in _LOCAL_HOSTS
        pubsub_msg = (
            f"Shared Redis pubsub configured on '{redis_host}'."
            if pubsub_ok
            else f"Redis pubsub selected but REDIS_URL is missing or local-only (host={redis_host!r})."
        )
    elif pubsub in {"postgres_notify", "listen_notify", "postgres"}:
        pubsub_ok = pg_ok and pool_ok
        pubsub_msg = (
            "Shared PostgreSQL LISTEN/NOTIFY pubsub configured over external Postgres."
            if pubsub_ok
            else "PostgreSQL LISTEN/NOTIFY requires external Postgres without transaction pooling."
        )
    else:
        pubsub_ok = False
        pubsub_msg = f"Unsupported or disabled pubsub backend {pubsub!r} for HA."
    checks.append(
        HAReadinessCheck(
            code="ha.shared_pubsub",
            passed=pubsub_ok,
            severity="info" if pubsub_ok else req_sev,
            message=pubsub_msg,
            remediation="Configure pubsub_backend='postgres_notify' over external Postgres or pubsub_backend='redis' with external REDIS_URL.",
        )
    )

    # 5. No local-only session store
    sess = (cfg.session_store or "").strip().lower()
    sess_ok = sess in {"postgres", "postgresql", "redis"}
    checks.append(
        HAReadinessCheck(
            code="ha.shared_sessions",
            passed=sess_ok,
            severity="info" if sess_ok else req_sev,
            message=(
                f"Shared session store '{sess}' configured."
                if sess_ok
                else f"Session store '{sess}' is local-only and breaks multi-replica auth."
            ),
            remediation="Use Postgres-backed sessions (identity_sessions) or shared Redis.",
        )
    )

    # 6. Shared keyring & BOSS_MASTER_KEY_AUTOCREATE=0
    keyring = (cfg.keyring_provider or "").strip().lower()
    keyring_ok = (keyring in SHARED_KEYRING_PROVIDERS) and (not cfg.master_key_autocreate)
    checks.append(
        HAReadinessCheck(
            code="ha.shared_keyring",
            passed=keyring_ok,
            severity="info" if keyring_ok else req_sev,
            message=(
                f"Shared keyring '{keyring}' with master_key_autocreate=False."
                if keyring_ok
                else (
                    f"Invalid HA keyring configuration: keyring_provider={keyring!r}, "
                    f"master_key_autocreate={cfg.master_key_autocreate}."
                )
            ),
            remediation="Pre-provision master/run-data keys via Kubernetes Secret, Vault Transit, or cloud KMS and set BOSS_MASTER_KEY_AUTOCREATE=0.",
        )
    )

    # 7. Readiness & liveness probes enabled
    probes_ok = bool(cfg.readiness_probes_enabled and cfg.liveness_probes_enabled)
    checks.append(
        HAReadinessCheck(
            code="ha.probes_enabled",
            passed=probes_ok,
            severity="info" if probes_ok else req_sev,
            message=(
                "Readiness and liveness probes enabled."
                if probes_ok
                else (
                    f"Probes incomplete: readiness={cfg.readiness_probes_enabled}, "
                    f"liveness={cfg.liveness_probes_enabled}."
                )
            ),
            remediation="Enable HTTP readinessProbe and livenessProbe on /health for all API replicas.",
        )
    )

    # 8. Unique worker IDs (no hardcoded single-host ID)
    wid = (cfg.worker_id_template or "").strip()
    wid_ok = bool(wid) and (
        cfg.worker_replicas <= 1 or wid not in _HARDCODED_WORKER_IDS
    )
    checks.append(
        HAReadinessCheck(
            code="ha.unique_worker_ids",
            passed=wid_ok,
            severity="info" if wid_ok else req_sev,
            message=(
                f"Worker ID template '{wid}' produces unique per-replica identities."
                if wid_ok
                else f"Hardcoded worker ID '{wid}' causes lease collisions with worker_replicas={cfg.worker_replicas}."
            ),
            remediation="Derive BOSS_WORKER_ID from Kubernetes downward API metadata.name.",
        )
    )

    # 9. Lease TTL, heartbeat, and self-fencing bounds
    timing_ok = (
        cfg.lease_ttl_seconds > 0
        and 0 < cfg.heartbeat_interval_seconds < cfg.lease_ttl_seconds
        and 0 < cfg.self_fence_after_seconds < cfg.lease_ttl_seconds
    )
    checks.append(
        HAReadinessCheck(
            code="ha.lease_and_self_fence_timing",
            passed=timing_ok,
            severity="info" if timing_ok else req_sev,
            message=(
                f"Lease timing valid: ttl={cfg.lease_ttl_seconds}s, "
                f"heartbeat={cfg.heartbeat_interval_seconds}s, "
                f"self_fence={cfg.self_fence_after_seconds}s."
                if timing_ok
                else (
                    f"Invalid lease/self-fence timing: ttl={cfg.lease_ttl_seconds}s, "
                    f"heartbeat={cfg.heartbeat_interval_seconds}s, "
                    f"self_fence={cfg.self_fence_after_seconds}s "
                    "(heartbeat and self_fence must be strictly less than lease_ttl)."
                )
            ),
            remediation="Use HA defaults: lease_ttl=60s, heartbeat=15s, self_fence=30s.",
        )
    )

    # 10. Zero-downtime rolling updates + PDB + shared artifact store (warnings/errors)
    artifact_backend = (cfg.artifact_store_backend or "").strip().lower()
    artifact_ok = artifact_backend in {"s3", "gcs", "azure_blob", "object_store"}
    checks.append(
        HAReadinessCheck(
            code="ha.shared_artifact_store",
            passed=artifact_ok,
            severity="info" if artifact_ok else ("warning" if is_ha else "info"),
            message=(
                f"Shared object storage '{artifact_backend}' configured for artifacts and backups."
                if artifact_ok
                else f"Artifact store '{artifact_backend}' is node-local; use S3/GCS/Azure object storage in HA."
            ),
            remediation="Configure S3-compatible object storage for artifacts and backups.",
        )
    )

    zdt_ok = cfg.rolling_update_max_unavailable == 0 and cfg.pdb_enabled
    checks.append(
        HAReadinessCheck(
            code="ha.zero_downtime_rollout",
            passed=zdt_ok,
            severity="info" if zdt_ok else ("warning" if is_ha else "info"),
            message=(
                "Zero-downtime rolling updates (maxUnavailable=0) and PDBs enabled."
                if zdt_ok
                else (
                    f"Zero-downtime safeguards incomplete: "
                    f"maxUnavailable={cfg.rolling_update_max_unavailable}, pdb_enabled={cfg.pdb_enabled}."
                )
            ),
            remediation="Set rollingUpdate.maxUnavailable=0 on API Deployment and enable PodDisruptionBudgets.",
        )
    )

    errors = [c.message for c in checks if not c.passed and c.severity == "error"]
    warnings = [c.message for c in checks if not c.passed and c.severity == "warning"]
    return HAReadinessReport(
        ready=len(errors) == 0,
        profile=profile,
        checks=checks,
        errors=errors,
        warnings=warnings,
    )


# ==============================================================================
# 4. Chaos / Kill-Replica Failover Simulator
# ==============================================================================


@dataclass
class _SimulatedRun:
    run_id: str
    code_version: str
    steps: list[str]
    completed_steps: list[str] = field(default_factory=list)
    checkpoint_step_index: int = -1
    checkpoint_ref: Optional[str] = None
    status: str = "queued"  # queued | running | completed
    lease_owner: Optional[str] = None
    lease_expires_at: Optional[datetime] = None
    fence_epoch: int = 0


@dataclass(frozen=True)
class FailoverSimulationReport:
    """Deterministic audit report from a mid-build replica SIGKILL failover run."""

    passed: bool
    total_runs: int
    completed_runs: int
    dropped_runs: int
    duplicate_receipts: int
    duplicate_budget_reservations: int
    completed_steps_repeated: int
    reclaimed_runs: int
    stale_writes_rejected: int
    initial_leader_token: int
    failover_leader_token: int
    detection_latency_seconds: float
    receipts: list[dict[str, Any]]
    timeline: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def simulate_replica_failover(
    *,
    num_runs: int = 4,
    steps_per_run: Sequence[str] = ("plan", "implement", "verify", "publish_pr"),
    kill_after_step_index: int = 1,
    lease_ttl_seconds: int = 60,
    scheduler_ttl_seconds: int = 30,
    replica_a_id: str = "boss-worker-a",
    replica_b_id: str = "boss-worker-b",
    code_version: str = "1.3.1",
    simulate_zombie_write: bool = True,
) -> FailoverSimulationReport:
    """Deterministically simulate killing Replica A mid-build and failing over to Replica B.

    Proves:
    - Replica B detects expired lease after ``lease_ttl_seconds`` and acquires
      scheduler leadership with a strictly higher fencing token.
    - Every in-flight run is reclaimed with a higher ``fence_epoch`` and resumes
      from its exact last checkpoint without repeating already-completed steps.
    - Zombie writes / duplicate receipt attempts from killed/partitioned
      Replica A are fenced and rejected.
    - **0 dropped runs, 0 duplicate receipts, 0 duplicate budget reservations**.
    """
    if num_runs <= 0:
        raise ValueError("num_runs must be positive")
    step_list = list(steps_per_run)
    if not step_list:
        raise ValueError("steps_per_run must be non-empty")
    if kill_after_step_index < 0 or kill_after_step_index >= len(step_list):
        raise ValueError(
            "kill_after_step_index must be within [0, len(steps_per_run) - 1]"
        )

    sim_now = [datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)]

    def clock() -> datetime:
        return sim_now[0]

    def advance(seconds: int) -> None:
        sim_now[0] = sim_now[0] + timedelta(seconds=seconds)

    elector = LeaderElector(
        ttl_seconds=scheduler_ttl_seconds,
        heartbeat_interval_seconds=max(1, scheduler_ttl_seconds // 3),
        self_fence_after_seconds=scheduler_ttl_seconds,
        clock=clock,
    )

    runs: dict[str, _SimulatedRun] = {
        f"run_{idx + 1:03d}": _SimulatedRun(
            run_id=f"run_{idx + 1:03d}",
            code_version=code_version,
            steps=list(step_list),
        )
        for idx in range(num_runs)
    }

    receipts_by_dedupe: dict[str, dict[str, Any]] = {}
    budget_reservations_by_key: dict[str, dict[str, Any]] = {}
    step_execution_counts: dict[tuple[str, str], int] = {}
    timeline: list[dict[str, Any]] = []
    duplicate_receipts = 0
    duplicate_reservations = 0
    stale_writes_rejected = 0
    reclaimed_runs = 0

    def record_event(kind: str, **payload: Any) -> None:
        timeline.append(
            {"ts": clock().isoformat(), "kind": kind, **payload}
        )

    def claim_run_lease(run: _SimulatedRun, worker_id: str) -> int:
        if (
            run.lease_owner is not None
            and run.lease_expires_at is not None
            and clock() < run.lease_expires_at
            and run.lease_owner != worker_id
        ):
            raise RuntimeError(f"run {run.run_id} actively leased by {run.lease_owner}")
        run.fence_epoch += 1
        run.lease_owner = worker_id
        run.lease_expires_at = clock() + timedelta(seconds=lease_ttl_seconds)
        run.status = "running"
        record_event(
            "run.claimed",
            run_id=run.run_id,
            worker_id=worker_id,
            fence_epoch=run.fence_epoch,
            checkpoint_step_index=run.checkpoint_step_index,
        )
        return run.fence_epoch

    def reserve_budget(run: _SimulatedRun, step_name: str, worker_id: str, epoch: int) -> bool:
        nonlocal duplicate_reservations, stale_writes_rejected
        if run.lease_owner != worker_id or run.fence_epoch != epoch:
            stale_writes_rejected += 1
            record_event(
                "budget.fenced_reject",
                run_id=run.run_id,
                step=step_name,
                worker_id=worker_id,
                attempted_epoch=epoch,
                current_epoch=run.fence_epoch,
            )
            return False
        res_key = f"budget:{run.run_id}:{step_name}"
        if res_key in budget_reservations_by_key:
            # Idempotent reuse on in-flight redo does NOT double-reserve.
            return True
        budget_reservations_by_key[res_key] = {
            "reservation_key": res_key,
            "run_id": run.run_id,
            "step": step_name,
            "worker_id": worker_id,
            "fence_epoch": epoch,
            "amount_usd_micros": 100_000,
        }
        return True

    def commit_step_and_receipt(
        run: _SimulatedRun,
        step_index: int,
        worker_id: str,
        epoch: int,
    ) -> bool:
        nonlocal duplicate_receipts, stale_writes_rejected
        step_name = run.steps[step_index]
        # Fence check before external side effect & receipt write (HA_CONTROL_PLANE.md §3.11)
        if run.lease_owner != worker_id or run.fence_epoch != epoch:
            stale_writes_rejected += 1
            record_event(
                "step.fenced_reject",
                run_id=run.run_id,
                step=step_name,
                worker_id=worker_id,
                attempted_epoch=epoch,
                current_epoch=run.fence_epoch,
            )
            return False

        dedupe_key = f"receipt:{run.run_id}:{step_name}"
        if dedupe_key in receipts_by_dedupe:
            duplicate_receipts += 1
            return False

        step_execution_counts[(run.run_id, step_name)] = (
            step_execution_counts.get((run.run_id, step_name), 0) + 1
        )
        checkpoint_ref = f"refs/boss/checkpoints/{run.run_id}/{step_name}"
        receipts_by_dedupe[dedupe_key] = {
            "dedupe_key": dedupe_key,
            "run_id": run.run_id,
            "step": step_name,
            "worker_id": worker_id,
            "fence_epoch": epoch,
            "checkpoint_ref": checkpoint_ref,
            "committed_at": clock().isoformat(),
        }
        run.completed_steps.append(step_name)
        run.checkpoint_step_index = step_index
        run.checkpoint_ref = checkpoint_ref
        if step_index == len(run.steps) - 1:
            run.status = "completed"
        record_event(
            "step.checkpointed",
            run_id=run.run_id,
            step=step_name,
            worker_id=worker_id,
            fence_epoch=epoch,
            checkpoint_ref=checkpoint_ref,
        )
        return True

    # Phase 1: Replica A becomes scheduler leader, claims all runs, checkpoints
    # steps 0 .. kill_after_step_index - 1, and starts kill_after_step_index.
    leader_a = elector.acquire(replica_a_id, family="schedule_ticks")
    assert leader_a is not None
    initial_token = leader_a.fencing_token
    record_event(
        "leader.acquired",
        holder_id=replica_a_id,
        fencing_token=initial_token,
    )

    replica_a_epochs: dict[str, int] = {}
    for run in runs.values():
        epoch_a = claim_run_lease(run, replica_a_id)
        replica_a_epochs[run.run_id] = epoch_a
        for step_idx in range(kill_after_step_index):
            step_name = run.steps[step_idx]
            assert reserve_budget(run, step_name, replica_a_id, epoch_a)
            assert commit_step_and_receipt(run, step_idx, replica_a_id, epoch_a)
        # Start the in-flight step (budget reserved, work started, NOT yet checkpointed).
        inflight_step = run.steps[kill_after_step_index]
        assert reserve_budget(run, inflight_step, replica_a_id, epoch_a)
        record_event(
            "step.started_inflight",
            run_id=run.run_id,
            step=inflight_step,
            worker_id=replica_a_id,
            fence_epoch=epoch_a,
        )

    # Phase 2: SIGKILL Replica A mid-build!
    kill_time = clock()
    record_event(
        "chaos.replica_sigkill",
        killed_replica=replica_a_id,
        inflight_runs=len(runs),
        inflight_step=step_list[kill_after_step_index],
    )

    # Advance past both scheduler TTL and job lease TTL so Replica B detects expiry.
    wait_seconds = max(lease_ttl_seconds, scheduler_ttl_seconds) + 1
    advance(wait_seconds)
    detection_latency = (clock() - kill_time).total_seconds()

    # Phase 3: Replica B acquires leadership with a strictly higher fencing token
    # and reclaims every expired run from its exact checkpoint.
    leader_b = elector.acquire(replica_b_id, family="schedule_ticks")
    assert leader_b is not None
    failover_token = leader_b.fencing_token
    record_event(
        "leader.failover_acquired",
        holder_id=replica_b_id,
        fencing_token=failover_token,
        previous_token=initial_token,
    )

    for run in runs.values():
        if run.status != "completed" and (
            run.lease_expires_at is None or clock() >= run.lease_expires_at
        ):
            reclaimed_runs += 1
            epoch_b = claim_run_lease(run, replica_b_id)

            # Optional zombie/split-brain probe: killed/partitioned Replica A
            # tries to commit the old in-flight step with its stale epoch & leader lease.
            if simulate_zombie_write:
                commit_step_and_receipt(
                    run,
                    kill_after_step_index,
                    replica_a_id,
                    replica_a_epochs[run.run_id],
                )
                try:
                    elector.execute_fenced(
                        leader_a,
                        lambda _lease: None,
                    )
                except StaleLeaderError:
                    stale_writes_rejected += 1
                    record_event(
                        "leader.stale_tick_rejected",
                        holder_id=replica_a_id,
                        stale_token=leader_a.fencing_token,
                        active_token=leader_b.fencing_token,
                    )

            # Resume from the exact checkpoint (next uncheckpointed step).
            resume_from = run.checkpoint_step_index + 1
            for step_idx in range(resume_from, len(run.steps)):
                step_name = run.steps[step_idx]
                assert reserve_budget(run, step_name, replica_b_id, epoch_b)
                assert commit_step_and_receipt(run, step_idx, replica_b_id, epoch_b)

    completed_runs = sum(1 for r in runs.values() if r.status == "completed")
    dropped_runs = len(runs) - completed_runs
    completed_steps_repeated = sum(
        max(0, count - 1) for count in step_execution_counts.values()
    )
    expected_receipts = len(runs) * len(step_list)

    passed = (
        dropped_runs == 0
        and completed_runs == len(runs)
        and duplicate_receipts == 0
        and duplicate_reservations == 0
        and completed_steps_repeated == 0
        and len(receipts_by_dedupe) == expected_receipts
        and len(budget_reservations_by_key) == expected_receipts
        and failover_token > initial_token
        and reclaimed_runs == len(runs)
        and (not simulate_zombie_write or stale_writes_rejected > 0)
    )

    return FailoverSimulationReport(
        passed=passed,
        total_runs=len(runs),
        completed_runs=completed_runs,
        dropped_runs=dropped_runs,
        duplicate_receipts=duplicate_receipts,
        duplicate_budget_reservations=duplicate_reservations,
        completed_steps_repeated=completed_steps_repeated,
        reclaimed_runs=reclaimed_runs,
        stale_writes_rejected=stale_writes_rejected,
        initial_leader_token=initial_token,
        failover_leader_token=failover_token,
        detection_latency_seconds=detection_latency,
        receipts=list(receipts_by_dedupe.values()),
        timeline=timeline,
    )


__all__ = [
    "BudgetGovernorState",
    "FailoverSimulationReport",
    "HAClusterConfig",
    "HAReadinessCheck",
    "HAReadinessReport",
    "HARD_STOP_BUDGET_STATES",
    "InMemoryLeaseBackend",
    "LeaderElector",
    "LeadershipLease",
    "PostgresLeaseBackend",
    "SHARED_KEYRING_PROVIDERS",
    "SINGLETON_TICK_FAMILIES",
    "StaleLeaderError",
    "THROTTLE_BUDGET_STATES",
    "VersionPoolDemand",
    "VersionPoolScaling",
    "WorkerScalingDecision",
    "advisory_lock_key_for_family",
    "compute_worker_scaling_decision",
    "simulate_replica_failover",
    "validate_ha_readiness",
]
