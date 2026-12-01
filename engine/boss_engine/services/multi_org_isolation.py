"""Hard Multi-Org Tenant Isolation Service (BOSSAPP-1523).

Provides hard multi-tenant separation across every BOSS isolation boundary on a
single install:

1. **Per-Org CMK Key Envelope Isolation (`OrgKeyring`)**:
   Each organisation owns distinct AES-256-GCM key material per generation.
   Every sealed envelope binds ``org_id``, ``key_ref``, ``generation``, and
   ``resource_scope`` into AEAD Additional Authenticated Data (AAD), so Org B
   cannot decrypt Org A's ciphertext even with direct access to the raw blob
   and nonce.
2. **Per-Org Tenant Boundary Guard (`TenantIsolationEngine`)**:
   Enforces hard confinement across:
   - Data, projects, and workflow/code runs
   - Secrets & per-org CMK envelopes + zero-downtime key-generation rotation
   - Per-org SSO / SCIM IdP bindings (Org A IdP cannot mint tokens/roles for Org B)
   - Per-org MCP URL allowlists (Org A allowlist never grants Org B)
   - Per-org budget/quota walls (Org A spend exhaustion never blocks Org B, and
     Org A can never draw from Org B's budget)
   - Loopback / agent principal token scopes (Org A tokens are refused on Org B)
   - Cross-org super-admin break-glass (denied by default; permitted ONLY with
     explicit non-empty ``reason`` + ``audit_id`` and an immutable audit record)
3. **Single-Org Install Migration (`migrate_single_org_install`)**:
   Idempotently upgrades an existing single-org BOSS install into multi-org
   isolation mode, preserving all existing projects and identities under the
   default org and recording a canonical ``Receipt`` with a stable ``dedupe_key``.
4. **Postgres RLS & Persistence Helpers**:
   Applies transaction-scoped ``boss.current_org_id`` (and audited
   ``boss.super_admin_audit_id``) settings and manages ``org_isolation_policies``
   and ``org_super_admin_audit`` rows.
"""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import hmac
import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import urlparse

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import text

from .core import json_hash, make_id, stable_dedupe_key

VALID_MCP_ALLOWLIST_MODES = frozenset({"enforce", "audit", "disabled"})
VALID_POLICY_STATUSES = frozenset({"active", "enforced", "migrating", "suspended"})
_ENVELOPE_AAD_PREFIX = b"boss-org-cmk-v1"
_AAD_SEP = b"\x1f"
_DEFAULT_MIGRATION_EFFECT_KIND = "multi_org_migration"


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_non_empty(value: str, field_name: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        raise InvalidIsolationPolicyError(
            f"{field_name} must be a non-empty string", code=f"invalid_{field_name}"
        )
    return cleaned


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class MultiOrgIsolationError(Exception):
    """Base error for multi-org isolation enforcement."""

    def __init__(self, message: str, *, code: str = "multi_org_isolation_error") -> None:
        super().__init__(message)
        self.code = code


class InvalidIsolationPolicyError(MultiOrgIsolationError):
    """Raised when an org isolation policy payload or argument is invalid."""


class CrossOrgAccessDeniedError(MultiOrgIsolationError):
    """Raised whenever an actor attempts unauthorized cross-org access."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "cross_org_access_denied",
        actor_org_id: str = "",
        target_org_id: str = "",
    ) -> None:
        super().__init__(message, code=code)
        self.actor_org_id = actor_org_id
        self.target_org_id = target_org_id


class OrgKeyringError(MultiOrgIsolationError):
    """Raised for per-org CMK keyring failures."""


class CrossOrgDecryptError(OrgKeyringError):
    """Raised when ciphertext fails org-bound key or AAD authentication."""

    def __init__(self, message: str, *, code: str = "cross_org_decrypt_refused") -> None:
        super().__init__(message, code=code)


class IdpBindingViolationError(CrossOrgAccessDeniedError):
    """Raised when an SSO/SCIM IdP attempts to act for a non-bound org."""


class McpAllowlistViolationError(CrossOrgAccessDeniedError):
    """Raised when an MCP server URL violates the org's MCP allowlist."""


class OrgBudgetExceededError(MultiOrgIsolationError):
    """Raised when an org's daily or monthly budget wall is exceeded."""

    def __init__(self, message: str, *, code: str = "org_budget_exceeded") -> None:
        super().__init__(message, code=code)


class SuperAdminAuditRequiredError(CrossOrgAccessDeniedError):
    """Raised when cross-org super-admin access lacks explicit reason or audit ID."""

    def __init__(self, message: str, *, code: str = "super_admin_audit_required") -> None:
        super().__init__(message, code=code)


class LoopbackScopeViolationError(CrossOrgAccessDeniedError):
    """Raised when a loopback or agent token attempts cross-org/cross-project access."""


# ---------------------------------------------------------------------------
# Typed Domain Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OrgIsolationPolicy:
    org_id: str
    cmk_key_ref: str
    cmk_generation: int = 1
    idp_binding_id: Optional[str] = None
    mcp_allowlist_mode: str = "enforce"
    daily_budget_ceiling_micros: int = 0
    monthly_budget_ceiling_micros: int = 0
    status: str = "active"
    metadata: dict[str, Any] = field(default_factory=dict)
    updated_by: str = "system"
    created_at: str = field(default_factory=_utc_iso)
    updated_at: str = field(default_factory=_utc_iso)

    def __post_init__(self) -> None:
        if not str(self.org_id or "").strip():
            raise InvalidIsolationPolicyError("org_id is required", code="invalid_org_id")
        if int(self.cmk_generation) < 1:
            raise InvalidIsolationPolicyError(
                "cmk_generation must be >= 1", code="invalid_cmk_generation"
            )
        if self.mcp_allowlist_mode not in VALID_MCP_ALLOWLIST_MODES:
            raise InvalidIsolationPolicyError(
                f"mcp_allowlist_mode must be one of {sorted(VALID_MCP_ALLOWLIST_MODES)}",
                code="invalid_mcp_allowlist_mode",
            )
        if self.status not in VALID_POLICY_STATUSES:
            raise InvalidIsolationPolicyError(
                f"status must be one of {sorted(VALID_POLICY_STATUSES)}",
                code="invalid_status",
            )
        if int(self.daily_budget_ceiling_micros) < 0:
            raise InvalidIsolationPolicyError(
                "daily_budget_ceiling_micros must be >= 0", code="invalid_daily_budget"
            )
        if int(self.monthly_budget_ceiling_micros) < 0:
            raise InvalidIsolationPolicyError(
                "monthly_budget_ceiling_micros must be >= 0", code="invalid_monthly_budget"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "org_id": self.org_id,
            "cmk_key_ref": self.cmk_key_ref,
            "cmk_generation": int(self.cmk_generation),
            "idp_binding_id": self.idp_binding_id,
            "mcp_allowlist_mode": self.mcp_allowlist_mode,
            "daily_budget_ceiling_micros": int(self.daily_budget_ceiling_micros),
            "monthly_budget_ceiling_micros": int(self.monthly_budget_ceiling_micros),
            "status": self.status,
            "metadata": dict(self.metadata),
            "updated_by": self.updated_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_mapping(cls, row: Mapping[str, Any]) -> "OrgIsolationPolicy":
        meta = row.get("metadata")
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except ValueError:
                meta = {}
        created = row.get("created_at")
        updated = row.get("updated_at")
        return cls(
            org_id=str(row["org_id"]),
            cmk_key_ref=str(row.get("cmk_key_ref") or ""),
            cmk_generation=int(row.get("cmk_generation") or 1),
            idp_binding_id=(
                str(row["idp_binding_id"]).strip()
                if row.get("idp_binding_id") not in (None, "")
                else None
            ),
            mcp_allowlist_mode=str(row.get("mcp_allowlist_mode") or "enforce"),
            daily_budget_ceiling_micros=int(row.get("daily_budget_ceiling_micros") or 0),
            monthly_budget_ceiling_micros=int(row.get("monthly_budget_ceiling_micros") or 0),
            status=str(row.get("status") or "active"),
            metadata=dict(meta) if isinstance(meta, Mapping) else {},
            updated_by=str(row.get("updated_by") or "system"),
            created_at=(
                created.isoformat()
                if hasattr(created, "isoformat")
                else str(created or _utc_iso())
            ),
            updated_at=(
                updated.isoformat()
                if hasattr(updated, "isoformat")
                else str(updated or _utc_iso())
            ),
        )


@dataclass(frozen=True)
class SealedEnvelope:
    """AES-256-GCM sealed secret envelope bound to a single org & key generation."""

    org_id: str
    key_ref: str
    generation: int
    resource_scope: str
    nonce_b64: str
    ciphertext_b64: str
    version: int = 1

    @property
    def nonce_bytes(self) -> bytes:
        return base64.b64decode(self.nonce_b64.encode("ascii"))

    @property
    def ciphertext_bytes(self) -> bytes:
        return base64.b64decode(self.ciphertext_b64.encode("ascii"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "org_id": self.org_id,
            "key_ref": self.key_ref,
            "generation": self.generation,
            "resource_scope": self.resource_scope,
            "nonce_b64": self.nonce_b64,
            "ciphertext_b64": self.ciphertext_b64,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SealedEnvelope":
        return cls(
            org_id=str(data["org_id"]),
            key_ref=str(data["key_ref"]),
            generation=int(data["generation"]),
            resource_scope=str(data.get("resource_scope") or "secret"),
            nonce_b64=str(data["nonce_b64"]),
            ciphertext_b64=str(data["ciphertext_b64"]),
            version=int(data.get("version") or 1),
        )


@dataclass(frozen=True)
class SuperAdminAuditRecord:
    """Immutable audit record for an explicit cross-org super-admin break-glass access."""

    audit_id: str
    actor: str
    actor_org_id: str
    target_org_id: str
    action: str
    resource_type: str
    resource_id: str
    reason: str
    ticket_ref: str = ""
    justification: str = ""
    created_at: str = field(default_factory=_utc_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "actor": self.actor,
            "actor_org_id": self.actor_org_id,
            "target_org_id": self.target_org_id,
            "action": self.action,
            "resource_type": self.resource_type,
            "resource_id": self.resource_id,
            "reason": self.reason,
            "ticket_ref": self.ticket_ref,
            "justification": self.justification,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class BudgetReservationRecord:
    reservation_id: str
    org_id: str
    amount_micros: int
    status: str
    dedupe_key: str
    consumed_micros: int = 0
    created_at: str = field(default_factory=_utc_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "reservation_id": self.reservation_id,
            "org_id": self.org_id,
            "amount_micros": self.amount_micros,
            "consumed_micros": self.consumed_micros,
            "status": self.status,
            "dedupe_key": self.dedupe_key,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class MigrationReceipt:
    """Canonical idempotent receipt for single-org -> multi-org install migration."""

    receipt_id: str
    dedupe_key: str
    org_id: str
    status: str  # "applied" | "replayed"
    migrated_projects: tuple[str, ...]
    migrated_identities: tuple[str, ...]
    policy: OrgIsolationPolicy
    created_at: str = field(default_factory=_utc_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "dedupe_key": self.dedupe_key,
            "org_id": self.org_id,
            "status": self.status,
            "migrated_projects": list(self.migrated_projects),
            "migrated_identities": list(self.migrated_identities),
            "policy": self.policy.to_dict(),
            "created_at": self.created_at,
        }


# ---------------------------------------------------------------------------
# 1. Per-Org CMK Key Envelope Isolation (OrgKeyring)
# ---------------------------------------------------------------------------


class OrgKeyring:
    """Per-org AES-256-GCM CMK envelope keyring with generation rotation & org-bound AAD.

    Each ``org_id`` maintains its own isolated map of ``generation -> 32-byte key``.
    No two orgs ever share raw key material, and every ciphertext authenticates
    ``org_id`` inside AES-GCM AAD so copying raw ciphertext + nonce across orgs
    always fails cryptographic verification.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._org_keys: dict[str, dict[int, bytes]] = {}
        self._active_gen: dict[str, int] = {}
        self._key_refs: dict[str, dict[int, str]] = {}

    @staticmethod
    def _default_key_ref(org_id: str, generation: int) -> str:
        return f"boss-cmk://{org_id}/gen-{generation}"

    @staticmethod
    def _derive_dek(master_key: bytes, *, org_id: str, key_ref: str, generation: int) -> bytes:
        """Domain-separated 256-bit DEK derivation bound to org_id, key_ref, and generation."""
        info = _AAD_SEP.join(
            [
                b"boss-org-dek-v1",
                org_id.encode("utf-8"),
                key_ref.encode("utf-8"),
                str(generation).encode("ascii"),
            ]
        )
        return hmac.new(master_key, info, hashlib.sha256).digest()

    @staticmethod
    def _build_aad(
        *,
        org_id: str,
        key_ref: str,
        generation: int,
        resource_scope: str,
        extra_aad: bytes = b"",
    ) -> bytes:
        return _AAD_SEP.join(
            [
                _ENVELOPE_AAD_PREFIX,
                org_id.encode("utf-8"),
                key_ref.encode("utf-8"),
                str(generation).encode("ascii"),
                resource_scope.encode("utf-8"),
                extra_aad,
            ]
        )

    def ensure_org_key(
        self,
        org_id: str,
        *,
        key_ref: Optional[str] = None,
        initial_material: Optional[bytes] = None,
    ) -> tuple[str, int]:
        """Provision generation 1 for ``org_id`` if absent; return ``(key_ref, active_generation)``."""
        clean_org = _require_non_empty(org_id, "org_id")
        with self._lock:
            if clean_org in self._active_gen:
                gen = self._active_gen[clean_org]
                return self._key_refs[clean_org][gen], gen
            raw = initial_material if initial_material is not None else secrets.token_bytes(32)
            if len(raw) != 32:
                raise OrgKeyringError(
                    "CMK key material must be exactly 32 bytes (256 bits)",
                    code="invalid_key_length",
                )
            ref = (key_ref or "").strip() or self._default_key_ref(clean_org, 1)
            self._org_keys[clean_org] = {1: bytes(raw)}
            self._key_refs[clean_org] = {1: ref}
            self._active_gen[clean_org] = 1
            return ref, 1

    def rotate_org_key(
        self,
        org_id: str,
        *,
        key_ref: Optional[str] = None,
        new_material: Optional[bytes] = None,
    ) -> tuple[str, int]:
        """Rotate ``org_id`` to ``generation + 1`` without affecting any other org."""
        clean_org = _require_non_empty(org_id, "org_id")
        with self._lock:
            if clean_org not in self._active_gen:
                return self.ensure_org_key(
                    clean_org, key_ref=key_ref, initial_material=new_material
                )
            next_gen = self._active_gen[clean_org] + 1
            raw = new_material if new_material is not None else secrets.token_bytes(32)
            if len(raw) != 32:
                raise OrgKeyringError(
                    "CMK key material must be exactly 32 bytes (256 bits)",
                    code="invalid_key_length",
                )
            ref = (key_ref or "").strip() or self._default_key_ref(clean_org, next_gen)
            self._org_keys[clean_org][next_gen] = bytes(raw)
            self._key_refs[clean_org][next_gen] = ref
            self._active_gen[clean_org] = next_gen
            return ref, next_gen

    def active_generation(self, org_id: str) -> int:
        clean_org = _require_non_empty(org_id, "org_id")
        with self._lock:
            if clean_org not in self._active_gen:
                raise OrgKeyringError(f"no CMK registered for org {clean_org!r}", code="missing_org_key")
            return self._active_gen[clean_org]

    def active_key_ref(self, org_id: str) -> str:
        clean_org = _require_non_empty(org_id, "org_id")
        with self._lock:
            if clean_org not in self._active_gen:
                raise OrgKeyringError(f"no CMK registered for org {clean_org!r}", code="missing_org_key")
            gen = self._active_gen[clean_org]
            return self._key_refs[clean_org][gen]

    def key_fingerprint(self, org_id: str, generation: Optional[int] = None) -> str:
        """Non-secret SHA-256 fingerprint of an org's derived DEK (for verification/audit)."""
        clean_org = _require_non_empty(org_id, "org_id")
        with self._lock:
            if clean_org not in self._active_gen:
                raise OrgKeyringError(f"no CMK registered for org {clean_org!r}", code="missing_org_key")
            gen = self._active_gen[clean_org] if generation is None else int(generation)
            if gen not in self._org_keys[clean_org]:
                raise OrgKeyringError(
                    f"unknown generation {gen} for org {clean_org!r}", code="unknown_generation"
                )
            ref = self._key_refs[clean_org][gen]
            dek = self._derive_dek(
                self._org_keys[clean_org][gen], org_id=clean_org, key_ref=ref, generation=gen
            )
            return hashlib.sha256(b"fingerprint:" + dek).hexdigest()[:24]

    def seal(
        self,
        org_id: str,
        plaintext: bytes | str,
        *,
        resource_scope: str = "secret",
        extra_aad: bytes = b"",
        generation: Optional[int] = None,
    ) -> SealedEnvelope:
        """Seal plaintext under ``org_id``'s AES-256-GCM DEK with org-bound AAD."""
        clean_org = _require_non_empty(org_id, "org_id")
        clean_scope = _require_non_empty(resource_scope, "resource_scope")
        data = plaintext.encode("utf-8") if isinstance(plaintext, str) else bytes(plaintext)
        with self._lock:
            if clean_org not in self._active_gen:
                self.ensure_org_key(clean_org)
            gen = self._active_gen[clean_org] if generation is None else int(generation)
            if gen not in self._org_keys[clean_org]:
                raise OrgKeyringError(
                    f"unknown key generation {gen} for org {clean_org!r}", code="unknown_generation"
                )
            ref = self._key_refs[clean_org][gen]
            dek = self._derive_dek(
                self._org_keys[clean_org][gen], org_id=clean_org, key_ref=ref, generation=gen
            )
        nonce = secrets.token_bytes(12)
        aad = self._build_aad(
            org_id=clean_org,
            key_ref=ref,
            generation=gen,
            resource_scope=clean_scope,
            extra_aad=extra_aad,
        )
        ciphertext = AESGCM(dek).encrypt(nonce, data, aad)
        return SealedEnvelope(
            org_id=clean_org,
            key_ref=ref,
            generation=gen,
            resource_scope=clean_scope,
            nonce_b64=base64.b64encode(nonce).decode("ascii"),
            ciphertext_b64=base64.b64encode(ciphertext).decode("ascii"),
        )

    def unseal(
        self,
        caller_org_id: str,
        envelope: SealedEnvelope,
        *,
        resource_scope: Optional[str] = None,
        extra_aad: bytes = b"",
    ) -> bytes:
        """Unseal an envelope strictly as ``caller_org_id``.

        Refuses immediately if ``envelope.org_id != caller_org_id`` AND validates
        AES-256-GCM AAD against ``caller_org_id``'s own key material, so even a
        tampered envelope with rewritten ``org_id`` fails cryptographic decryption.
        """
        clean_org = _require_non_empty(caller_org_id, "caller_org_id")
        if envelope.org_id != clean_org:
            raise CrossOrgDecryptError(
                f"org {clean_org!r} cannot decrypt envelope sealed for org {envelope.org_id!r}",
                code="cross_org_envelope_mismatch",
            )
        expected_scope = resource_scope if resource_scope is not None else envelope.resource_scope
        if expected_scope != envelope.resource_scope:
            raise CrossOrgDecryptError(
                f"resource_scope mismatch: expected {expected_scope!r}, got {envelope.resource_scope!r}",
                code="resource_scope_mismatch",
            )
        return self.unseal_raw(
            clean_org,
            nonce=envelope.nonce_bytes,
            ciphertext=envelope.ciphertext_bytes,
            generation=envelope.generation,
            key_ref=envelope.key_ref,
            resource_scope=expected_scope,
            extra_aad=extra_aad,
        )

    def unseal_raw(
        self,
        caller_org_id: str,
        *,
        nonce: bytes,
        ciphertext: bytes,
        generation: int,
        key_ref: Optional[str] = None,
        resource_scope: str = "secret",
        extra_aad: bytes = b"",
    ) -> bytes:
        """Attempt raw AES-256-GCM decryption strictly under ``caller_org_id``'s key and AAD."""
        clean_org = _require_non_empty(caller_org_id, "caller_org_id")
        with self._lock:
            org_generations = self._org_keys.get(clean_org)
            if not org_generations or int(generation) not in org_generations:
                raise CrossOrgDecryptError(
                    f"org {clean_org!r} does not hold key generation {generation}",
                    code="missing_org_key_generation",
                )
            stored_ref = self._key_refs[clean_org][int(generation)]
            effective_ref = stored_ref if key_ref is None else str(key_ref)
            dek = self._derive_dek(
                org_generations[int(generation)],
                org_id=clean_org,
                key_ref=stored_ref,
                generation=int(generation),
            )
        aad = self._build_aad(
            org_id=clean_org,
            key_ref=effective_ref,
            generation=int(generation),
            resource_scope=resource_scope,
            extra_aad=extra_aad,
        )
        try:
            return AESGCM(dek).decrypt(nonce, ciphertext, aad)
        except InvalidTag as exc:
            raise CrossOrgDecryptError(
                f"AEAD tag verification failed for org {clean_org!r}",
                code="aead_authentication_failed",
            ) from exc

    def rewrap(
        self,
        org_id: str,
        envelope: SealedEnvelope,
        *,
        extra_aad: bytes = b"",
    ) -> SealedEnvelope:
        """Decrypt ``envelope`` under its original generation and re-seal under active generation."""
        plaintext = self.unseal(org_id, envelope, extra_aad=extra_aad)
        return self.seal(
            org_id,
            plaintext,
            resource_scope=envelope.resource_scope,
            extra_aad=extra_aad,
        )


# ---------------------------------------------------------------------------
# 2. Per-Org Tenant Boundary Guard (TenantIsolationEngine)
# ---------------------------------------------------------------------------


def _normalize_url(url: str) -> str:
    cleaned = str(url or "").strip()
    if not cleaned:
        raise InvalidIsolationPolicyError("URL must be non-empty", code="invalid_url")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise InvalidIsolationPolicyError(
            f"URL must be an absolute http(s) URL, got {cleaned!r}", code="invalid_url"
        )
    return cleaned


def _url_matches_pattern(url: str, pattern: str) -> bool:
    pat = str(pattern or "").strip()
    if not pat:
        return False
    norm_url = url.rstrip("/")
    norm_pat = pat.rstrip("/")
    if norm_url == norm_pat:
        return True
    if "*" in norm_pat or "?" in norm_pat:
        return fnmatch.fnmatch(norm_url, norm_pat) or fnmatch.fnmatch(url, pat)
    # Prefix match on exact origin/path boundary
    return norm_url.startswith(norm_pat + "/")


class TenantIsolationEngine:
    """Stateful, deterministic multi-org isolation guard covering all 7 isolation planes."""

    def __init__(
        self,
        *,
        keyring: Optional[OrgKeyring] = None,
        token_signing_secret: Optional[bytes] = None,
    ) -> None:
        self._lock = threading.RLock()
        self.keyring = keyring or OrgKeyring()
        self._token_secret = token_signing_secret or secrets.token_bytes(32)

        # Policies & core org entities
        self._policies: dict[str, OrgIsolationPolicy] = {}
        self._projects: dict[str, dict[str, Any]] = {}  # project_id -> record(org_id, ...)
        self._runs: dict[str, dict[str, Any]] = {}  # run_id -> record(org_id, project_id, ...)
        self._identities: dict[str, dict[str, Any]] = {}  # identity_id -> record(org_id, ...)

        # Secrets (org_id -> secret_name -> SealedEnvelope)
        self._secrets: dict[str, dict[str, SealedEnvelope]] = {}

        # Per-org SSO / SCIM IdP bindings
        self._idp_bindings: dict[str, dict[str, Any]] = {}  # idp_binding_id -> {org_id, issuer, ...}

        # Per-org MCP URL allowlists
        self._mcp_allowlists: dict[str, tuple[str, ...]] = {}

        # Per-org budget walls & reservations
        self._budget_daily_spent: dict[str, int] = {}
        self._budget_monthly_spent: dict[str, int] = {}
        self._budget_reservations: dict[str, BudgetReservationRecord] = {}
        self._budget_dedupe: dict[tuple[str, str], str] = {}

        # Append-only cross-org super-admin break-glass audit log
        self._super_admin_audit: list[SuperAdminAuditRecord] = []
        self._super_admin_audit_by_id: dict[str, SuperAdminAuditRecord] = {}

        # Idempotent migration receipts (dedupe_key -> MigrationReceipt)
        self._migration_receipts: dict[str, MigrationReceipt] = {}

    # ---- Org & Policy Management -----------------------------------------

    def register_org(
        self,
        org_id: str,
        *,
        cmk_key_ref: Optional[str] = None,
        idp_binding_id: Optional[str] = None,
        mcp_allowlist_mode: str = "enforce",
        daily_budget_ceiling_micros: int = 0,
        monthly_budget_ceiling_micros: int = 0,
        status: str = "active",
        updated_by: str = "system",
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> OrgIsolationPolicy:
        clean_org = _require_non_empty(org_id, "org_id")
        with self._lock:
            key_ref, gen = self.keyring.ensure_org_key(clean_org, key_ref=cmk_key_ref)
            now = _utc_iso()
            existing = self._policies.get(clean_org)
            policy = OrgIsolationPolicy(
                org_id=clean_org,
                cmk_key_ref=key_ref,
                cmk_generation=gen,
                idp_binding_id=idp_binding_id,
                mcp_allowlist_mode=mcp_allowlist_mode,
                daily_budget_ceiling_micros=daily_budget_ceiling_micros,
                monthly_budget_ceiling_micros=monthly_budget_ceiling_micros,
                status=status,
                metadata=dict(metadata or {}),
                updated_by=updated_by,
                created_at=existing.created_at if existing else now,
                updated_at=now,
            )
            self._policies[clean_org] = policy
            self._secrets.setdefault(clean_org, {})
            self._mcp_allowlists.setdefault(clean_org, ())
            self._budget_daily_spent.setdefault(clean_org, 0)
            self._budget_monthly_spent.setdefault(clean_org, 0)
            return policy

    def get_policy(self, org_id: str) -> OrgIsolationPolicy:
        clean_org = _require_non_empty(org_id, "org_id")
        with self._lock:
            policy = self._policies.get(clean_org)
            if policy is None:
                raise InvalidIsolationPolicyError(
                    f"org {clean_org!r} has no isolation policy registered",
                    code="org_policy_not_found",
                )
            return policy

    def update_policy(
        self,
        actor_org_id: str,
        target_org_id: str,
        *,
        actor: str = "org_admin",
        cmk_key_ref: Optional[str] = None,
        cmk_generation: Optional[int] = None,
        idp_binding_id: Optional[str] = None,
        mcp_allowlist_mode: Optional[str] = None,
        daily_budget_ceiling_micros: Optional[int] = None,
        monthly_budget_ceiling_micros: Optional[int] = None,
        status: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        is_super_admin: bool = False,
        super_admin_reason: str = "",
        super_admin_audit_id: str = "",
    ) -> OrgIsolationPolicy:
        self.assert_org_access(
            actor_org_id,
            target_org_id,
            actor=actor,
            action="update_isolation_policy",
            resource_type="org_isolation_policy",
            resource_id=target_org_id,
            is_super_admin=is_super_admin,
            super_admin_reason=super_admin_reason,
            super_admin_audit_id=super_admin_audit_id,
        )
        with self._lock:
            existing = self._policies.get(target_org_id)
            if existing is None:
                existing = self.register_org(target_org_id, updated_by=actor)
            updated = OrgIsolationPolicy(
                org_id=target_org_id,
                cmk_key_ref=cmk_key_ref if cmk_key_ref is not None else existing.cmk_key_ref,
                cmk_generation=(
                    int(cmk_generation) if cmk_generation is not None else existing.cmk_generation
                ),
                idp_binding_id=(
                    idp_binding_id if idp_binding_id is not None else existing.idp_binding_id
                ),
                mcp_allowlist_mode=(
                    mcp_allowlist_mode
                    if mcp_allowlist_mode is not None
                    else existing.mcp_allowlist_mode
                ),
                daily_budget_ceiling_micros=(
                    int(daily_budget_ceiling_micros)
                    if daily_budget_ceiling_micros is not None
                    else existing.daily_budget_ceiling_micros
                ),
                monthly_budget_ceiling_micros=(
                    int(monthly_budget_ceiling_micros)
                    if monthly_budget_ceiling_micros is not None
                    else existing.monthly_budget_ceiling_micros
                ),
                status=status if status is not None else existing.status,
                metadata=dict(metadata) if metadata is not None else dict(existing.metadata),
                updated_by=actor,
                created_at=existing.created_at,
                updated_at=_utc_iso(),
            )
            self._policies[target_org_id] = updated
            return updated

    # ---- Cross-Org Guard & Super-Admin Break-Glass -----------------------

    def open_super_admin_break_glass(
        self,
        *,
        actor: str,
        actor_org_id: str,
        target_org_id: str,
        reason: str,
        ticket_ref: str = "",
        justification: str = "",
        action: str = "read",
        resource_type: str = "org",
        resource_id: str = "",
    ) -> SuperAdminAuditRecord:
        """Create an immutable break-glass audit record authorizing one cross-org access."""
        clean_actor = _require_non_empty(actor, "actor")
        clean_actor_org = _require_non_empty(actor_org_id, "actor_org_id")
        clean_target_org = _require_non_empty(target_org_id, "target_org_id")
        clean_reason = str(reason or "").strip()
        if not clean_reason:
            raise SuperAdminAuditRequiredError(
                "Cross-org super-admin access requires a non-empty reason",
                code="super_admin_reason_required",
            )
        record = SuperAdminAuditRecord(
            audit_id=make_id("saa"),
            actor=clean_actor,
            actor_org_id=clean_actor_org,
            target_org_id=clean_target_org,
            action=str(action or "read").strip() or "read",
            resource_type=str(resource_type or "org").strip(),
            resource_id=str(resource_id or clean_target_org).strip(),
            reason=clean_reason,
            ticket_ref=str(ticket_ref or "").strip(),
            justification=str(justification or "").strip(),
        )
        with self._lock:
            self._super_admin_audit.append(record)
            self._super_admin_audit_by_id[record.audit_id] = record
        return record

    def list_super_admin_audit(
        self, *, target_org_id: Optional[str] = None
    ) -> list[SuperAdminAuditRecord]:
        with self._lock:
            if target_org_id is None:
                return list(self._super_admin_audit)
            return [r for r in self._super_admin_audit if r.target_org_id == target_org_id]

    @staticmethod
    def rls_session_sql_settings(
        org_id: str, *, super_admin_audit_id: Optional[str] = None
    ) -> dict[str, str]:
        """Return Postgres session GUC settings consumed by ``boss_org_rls_allows()``."""
        settings = {"boss.current_org_id": _require_non_empty(org_id, "org_id")}
        if super_admin_audit_id is not None and str(super_admin_audit_id).strip():
            settings["boss.super_admin_audit_id"] = str(super_admin_audit_id).strip()
        else:
            settings["boss.super_admin_audit_id"] = ""
        return settings

    def assert_org_access(
        self,
        actor_org_id: str,
        target_org_id: str,
        *,
        actor: str = "unknown",
        action: str = "read",
        resource_type: str = "org",
        resource_id: str = "",
        is_super_admin: bool = False,
        super_admin_reason: str = "",
        super_admin_audit_id: str = "",
        ticket_ref: str = "",
        justification: str = "",
    ) -> dict[str, Any]:
        """Enforce hard org confinement; permit cross-org ONLY via audited super-admin break-glass."""
        clean_actor_org = _require_non_empty(actor_org_id, "actor_org_id")
        clean_target_org = _require_non_empty(target_org_id, "target_org_id")
        if clean_actor_org == clean_target_org:
            return {
                "allowed": True,
                "mode": "same_org",
                "org_id": clean_target_org,
                "audit_id": None,
            }
        if not is_super_admin:
            raise CrossOrgAccessDeniedError(
                f"Actor in org {clean_actor_org!r} cannot {action} {resource_type} in org {clean_target_org!r}",
                code="cross_org_access_denied",
                actor_org_id=clean_actor_org,
                target_org_id=clean_target_org,
            )
        clean_reason = str(super_admin_reason or "").strip()
        clean_audit_id = str(super_admin_audit_id or "").strip()
        if not clean_reason:
            raise SuperAdminAuditRequiredError(
                "Cross-org super-admin access denied: explicit non-empty reason is required",
                code="super_admin_reason_required",
            )
        if not clean_audit_id:
            raise SuperAdminAuditRequiredError(
                "Cross-org super-admin access denied: explicit non-empty audit_id is required",
                code="super_admin_audit_id_required",
            )
        with self._lock:
            existing = self._super_admin_audit_by_id.get(clean_audit_id)
            if existing is not None:
                if existing.target_org_id != clean_target_org:
                    raise SuperAdminAuditRequiredError(
                        f"Super-admin audit_id {clean_audit_id!r} is scoped to org "
                        f"{existing.target_org_id!r}, not {clean_target_org!r}",
                        code="super_admin_audit_org_mismatch",
                    )
                audit_record = existing
            else:
                audit_record = SuperAdminAuditRecord(
                    audit_id=clean_audit_id,
                    actor=str(actor or "super_admin").strip() or "super_admin",
                    actor_org_id=clean_actor_org,
                    target_org_id=clean_target_org,
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id or clean_target_org,
                    reason=clean_reason,
                    ticket_ref=ticket_ref,
                    justification=justification,
                )
                self._super_admin_audit.append(audit_record)
                self._super_admin_audit_by_id[audit_record.audit_id] = audit_record
        return {
            "allowed": True,
            "mode": "super_admin_break_glass",
            "org_id": clean_target_org,
            "audit_id": audit_record.audit_id,
            "audit_record": audit_record.to_dict(),
        }

    # ---- Plane 1: Data / Projects / Runs Confinement ---------------------

    def register_project(
        self, org_id: str, project_id: str, *, name: str = "", metadata: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        clean_org = _require_non_empty(org_id, "org_id")
        clean_proj = _require_non_empty(project_id, "project_id")
        with self._lock:
            if clean_org not in self._policies:
                self.register_org(clean_org)
            existing = self._projects.get(clean_proj)
            if existing is not None and existing["org_id"] != clean_org:
                raise CrossOrgAccessDeniedError(
                    f"Project {clean_proj!r} already belongs to org {existing['org_id']!r}",
                    code="project_org_conflict",
                    actor_org_id=clean_org,
                    target_org_id=existing["org_id"],
                )
            record = {
                "project_id": clean_proj,
                "org_id": clean_org,
                "name": name or clean_proj,
                "metadata": dict(metadata or {}),
            }
            self._projects[clean_proj] = record
            return dict(record)

    def register_run(
        self,
        org_id: str,
        project_id: str,
        run_id: str,
        *,
        status: str = "running",
        payload: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        clean_org = _require_non_empty(org_id, "org_id")
        clean_proj = _require_non_empty(project_id, "project_id")
        clean_run = _require_non_empty(run_id, "run_id")
        with self._lock:
            proj = self._projects.get(clean_proj)
            if proj is None:
                raise InvalidIsolationPolicyError(
                    f"Unknown project {clean_proj!r}", code="project_not_found"
                )
            if proj["org_id"] != clean_org:
                raise CrossOrgAccessDeniedError(
                    f"Project {clean_proj!r} does not belong to org {clean_org!r}",
                    code="project_org_mismatch",
                    actor_org_id=clean_org,
                    target_org_id=proj["org_id"],
                )
            record = {
                "run_id": clean_run,
                "project_id": clean_proj,
                "org_id": clean_org,
                "status": status,
                "payload": dict(payload or {}),
            }
            self._runs[clean_run] = record
            return dict(record)

    def query_projects(
        self,
        actor_org_id: str,
        *,
        target_org_id: Optional[str] = None,
        actor: str = "user",
        is_super_admin: bool = False,
        super_admin_reason: str = "",
        super_admin_audit_id: str = "",
    ) -> list[dict[str, Any]]:
        effective_org = target_org_id or actor_org_id
        self.assert_org_access(
            actor_org_id,
            effective_org,
            actor=actor,
            action="list_projects",
            resource_type="project",
            resource_id="*",
            is_super_admin=is_super_admin,
            super_admin_reason=super_admin_reason,
            super_admin_audit_id=super_admin_audit_id,
        )
        with self._lock:
            return [
                dict(p) for p in self._projects.values() if p["org_id"] == effective_org
            ]

    def get_project(
        self,
        actor_org_id: str,
        project_id: str,
        *,
        actor: str = "user",
        is_super_admin: bool = False,
        super_admin_reason: str = "",
        super_admin_audit_id: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            proj = self._projects.get(project_id)
        if proj is None:
            raise InvalidIsolationPolicyError(
                f"Project {project_id!r} not found", code="project_not_found"
            )
        self.assert_org_access(
            actor_org_id,
            proj["org_id"],
            actor=actor,
            action="read_project",
            resource_type="project",
            resource_id=project_id,
            is_super_admin=is_super_admin,
            super_admin_reason=super_admin_reason,
            super_admin_audit_id=super_admin_audit_id,
        )
        return dict(proj)

    def query_runs(
        self,
        actor_org_id: str,
        *,
        target_org_id: Optional[str] = None,
        project_id: Optional[str] = None,
        actor: str = "user",
        is_super_admin: bool = False,
        super_admin_reason: str = "",
        super_admin_audit_id: str = "",
    ) -> list[dict[str, Any]]:
        effective_org = target_org_id or actor_org_id
        self.assert_org_access(
            actor_org_id,
            effective_org,
            actor=actor,
            action="list_runs",
            resource_type="run",
            resource_id=project_id or "*",
            is_super_admin=is_super_admin,
            super_admin_reason=super_admin_reason,
            super_admin_audit_id=super_admin_audit_id,
        )
        if project_id is not None:
            self.get_project(
                actor_org_id,
                project_id,
                actor=actor,
                is_super_admin=is_super_admin,
                super_admin_reason=super_admin_reason,
                super_admin_audit_id=super_admin_audit_id,
            )
        with self._lock:
            return [
                dict(r)
                for r in self._runs.values()
                if r["org_id"] == effective_org
                and (project_id is None or r["project_id"] == project_id)
            ]

    def get_run(
        self,
        actor_org_id: str,
        run_id: str,
        *,
        actor: str = "user",
        is_super_admin: bool = False,
        super_admin_reason: str = "",
        super_admin_audit_id: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            run = self._runs.get(run_id)
        if run is None:
            raise InvalidIsolationPolicyError(f"Run {run_id!r} not found", code="run_not_found")
        self.assert_org_access(
            actor_org_id,
            run["org_id"],
            actor=actor,
            action="read_run",
            resource_type="run",
            resource_id=run_id,
            is_super_admin=is_super_admin,
            super_admin_reason=super_admin_reason,
            super_admin_audit_id=super_admin_audit_id,
        )
        return dict(run)

    # ---- Plane 2: Secrets & Per-Org CMK Envelopes ------------------------

    def store_secret(
        self,
        actor_org_id: str,
        target_org_id: str,
        secret_name: str,
        plaintext: bytes | str,
        *,
        actor: str = "user",
        resource_scope: str = "secret",
    ) -> SealedEnvelope:
        self.assert_org_access(
            actor_org_id,
            target_org_id,
            actor=actor,
            action="write_secret",
            resource_type="secret",
            resource_id=secret_name,
        )
        clean_name = _require_non_empty(secret_name, "secret_name")
        with self._lock:
            if target_org_id not in self._policies:
                self.register_org(target_org_id)
            envelope = self.keyring.seal(
                target_org_id,
                plaintext,
                resource_scope=resource_scope,
                extra_aad=clean_name.encode("utf-8"),
            )
            self._secrets.setdefault(target_org_id, {})[clean_name] = envelope
            return envelope

    def get_secret_envelope(self, org_id: str, secret_name: str) -> SealedEnvelope:
        with self._lock:
            env = self._secrets.get(org_id, {}).get(secret_name)
            if env is None:
                raise OrgKeyringError(
                    f"Secret {secret_name!r} not found in org {org_id!r}",
                    code="secret_not_found",
                )
            return env

    def read_secret(
        self,
        actor_org_id: str,
        target_org_id: str,
        secret_name: str,
        *,
        actor: str = "user",
        is_super_admin: bool = False,
        super_admin_reason: str = "",
        super_admin_audit_id: str = "",
    ) -> bytes:
        self.assert_org_access(
            actor_org_id,
            target_org_id,
            actor=actor,
            action="read_secret",
            resource_type="secret",
            resource_id=secret_name,
            is_super_admin=is_super_admin,
            super_admin_reason=super_admin_reason,
            super_admin_audit_id=super_admin_audit_id,
        )
        env = self.get_secret_envelope(target_org_id, secret_name)
        decrypt_org = target_org_id if is_super_admin else actor_org_id
        return self.keyring.unseal(
            decrypt_org,
            env,
            resource_scope=env.resource_scope,
            extra_aad=secret_name.encode("utf-8"),
        )

    def rotate_org_cmk(self, org_id: str, *, actor: str = "org_admin") -> OrgIsolationPolicy:
        clean_org = _require_non_empty(org_id, "org_id")
        with self._lock:
            if clean_org not in self._policies:
                self.register_org(clean_org, updated_by=actor)
            key_ref, gen = self.keyring.rotate_org_key(clean_org)
            return self.update_policy(
                clean_org,
                clean_org,
                actor=actor,
                cmk_key_ref=key_ref,
                cmk_generation=gen,
            )

    # ---- Plane 3: Per-Org SSO / SCIM IdP Bindings ------------------------

    def bind_idp(
        self,
        org_id: str,
        idp_binding_id: str,
        *,
        issuer: str,
        protocol: str = "oidc",
        allowed_domains: Sequence[str] = (),
    ) -> dict[str, Any]:
        clean_org = _require_non_empty(org_id, "org_id")
        clean_idp = _require_non_empty(idp_binding_id, "idp_binding_id")
        clean_issuer = _require_non_empty(issuer, "issuer")
        with self._lock:
            existing = self._idp_bindings.get(clean_idp)
            if existing is not None and existing["org_id"] != clean_org:
                raise IdpBindingViolationError(
                    f"IdP binding {clean_idp!r} is exclusively bound to org {existing['org_id']!r} "
                    f"and cannot be bound to org {clean_org!r}",
                    code="idp_binding_org_conflict",
                    actor_org_id=clean_org,
                    target_org_id=existing["org_id"],
                )
            for other_id, other in self._idp_bindings.items():
                if other_id != clean_idp and other["issuer"] == clean_issuer and other["org_id"] != clean_org:
                    raise IdpBindingViolationError(
                        f"IdP issuer {clean_issuer!r} is already bound to org {other['org_id']!r}",
                        code="idp_issuer_org_conflict",
                        actor_org_id=clean_org,
                        target_org_id=other["org_id"],
                    )
            if clean_org not in self._policies:
                self.register_org(clean_org, idp_binding_id=clean_idp)
            else:
                self.update_policy(clean_org, clean_org, idp_binding_id=clean_idp)
            binding = {
                "idp_binding_id": clean_idp,
                "org_id": clean_org,
                "issuer": clean_issuer,
                "protocol": str(protocol or "oidc").lower(),
                "allowed_domains": tuple(str(d).lower().strip() for d in allowed_domains if str(d).strip()),
            }
            self._idp_bindings[clean_idp] = binding
            return dict(binding)

    def verify_idp_token_mint(
        self,
        idp_binding_id: str,
        target_org_id: str,
        *,
        issuer: Optional[str] = None,
        subject: str = "",
        roles: Sequence[str] = (),
        email: Optional[str] = None,
    ) -> dict[str, Any]:
        """Verify that ``idp_binding_id`` is exclusively bound to ``target_org_id`` before minting."""
        clean_idp = _require_non_empty(idp_binding_id, "idp_binding_id")
        clean_target = _require_non_empty(target_org_id, "target_org_id")
        with self._lock:
            binding = self._idp_bindings.get(clean_idp)
        if binding is None:
            raise IdpBindingViolationError(
                f"Unknown IdP binding {clean_idp!r}",
                code="idp_binding_not_found",
                target_org_id=clean_target,
            )
        if binding["org_id"] != clean_target:
            raise IdpBindingViolationError(
                f"IdP {clean_idp!r} (bound to org {binding['org_id']!r}) cannot mint tokens or "
                f"roles for org {clean_target!r}",
                code="idp_cross_org_mint_refused",
                actor_org_id=binding["org_id"],
                target_org_id=clean_target,
            )
        if issuer is not None and str(issuer).strip() != binding["issuer"]:
            raise IdpBindingViolationError(
                f"Issuer {issuer!r} does not match bound issuer {binding['issuer']!r}",
                code="idp_issuer_mismatch",
                actor_org_id=binding["org_id"],
                target_org_id=clean_target,
            )
        if email and binding["allowed_domains"]:
            domain = email.rsplit("@", 1)[-1].lower().strip()
            if domain not in binding["allowed_domains"]:
                raise IdpBindingViolationError(
                    f"Email domain {domain!r} is not allowed for org {clean_target!r}",
                    code="idp_domain_refused",
                    actor_org_id=binding["org_id"],
                    target_org_id=clean_target,
                )
        return {
            "allowed": True,
            "idp_binding_id": clean_idp,
            "org_id": clean_target,
            "subject": subject,
            "roles": list(roles),
        }

    # ---- Plane 4: Per-Org MCP URL Allowlists -----------------------------

    def set_mcp_allowlist(
        self,
        org_id: str,
        patterns: Sequence[str],
        *,
        mode: str = "enforce",
    ) -> dict[str, Any]:
        clean_org = _require_non_empty(org_id, "org_id")
        if mode not in VALID_MCP_ALLOWLIST_MODES:
            raise InvalidIsolationPolicyError(
                f"mcp_allowlist_mode must be one of {sorted(VALID_MCP_ALLOWLIST_MODES)}",
                code="invalid_mcp_allowlist_mode",
            )
        cleaned = tuple(str(p).strip() for p in patterns if str(p).strip())
        with self._lock:
            if clean_org not in self._policies:
                self.register_org(clean_org, mcp_allowlist_mode=mode)
            else:
                self.update_policy(clean_org, clean_org, mcp_allowlist_mode=mode)
            self._mcp_allowlists[clean_org] = cleaned
        return {"org_id": clean_org, "mode": mode, "patterns": list(cleaned)}

    def check_mcp_url_allowed(self, org_id: str, url: str) -> dict[str, Any]:
        """Evaluate ``url`` strictly against ``org_id``'s own allowlist — never another org's."""
        clean_org = _require_non_empty(org_id, "org_id")
        norm_url = _normalize_url(url)
        with self._lock:
            policy = self._policies.get(clean_org)
            mode = policy.mcp_allowlist_mode if policy else "enforce"
            patterns = self._mcp_allowlists.get(clean_org, ())
        if mode == "disabled":
            return {"allowed": True, "org_id": clean_org, "mode": "disabled", "matched": True}
        matched = any(_url_matches_pattern(norm_url, pat) for pat in patterns)
        if matched:
            return {"allowed": True, "org_id": clean_org, "mode": mode, "matched": True}
        if mode == "audit":
            return {
                "allowed": True,
                "org_id": clean_org,
                "mode": "audit",
                "matched": False,
                "audit_warning": True,
            }
        raise McpAllowlistViolationError(
            f"MCP URL {norm_url!r} is not allowlisted for org {clean_org!r}",
            code="mcp_url_not_allowlisted",
            actor_org_id=clean_org,
            target_org_id=clean_org,
        )

    # ---- Plane 5: Per-Org Budget & Quota Walls ---------------------------

    def configure_budget_wall(
        self,
        org_id: str,
        *,
        daily_ceiling_micros: int,
        monthly_ceiling_micros: int,
    ) -> OrgIsolationPolicy:
        clean_org = _require_non_empty(org_id, "org_id")
        with self._lock:
            if clean_org not in self._policies:
                return self.register_org(
                    clean_org,
                    daily_budget_ceiling_micros=daily_ceiling_micros,
                    monthly_budget_ceiling_micros=monthly_ceiling_micros,
                )
            return self.update_policy(
                clean_org,
                clean_org,
                daily_budget_ceiling_micros=daily_ceiling_micros,
                monthly_budget_ceiling_micros=monthly_ceiling_micros,
            )

    def _active_reserved_micros(self, org_id: str) -> int:
        return sum(
            r.amount_micros
            for r in self._budget_reservations.values()
            if r.org_id == org_id and r.status == "reserved"
        )

    def budget_status(self, org_id: str) -> dict[str, Any]:
        clean_org = _require_non_empty(org_id, "org_id")
        with self._lock:
            policy = self.get_policy(clean_org)
            daily_spent = self._budget_daily_spent.get(clean_org, 0)
            monthly_spent = self._budget_monthly_spent.get(clean_org, 0)
            reserved = self._active_reserved_micros(clean_org)
            daily_rem = (
                max(0, policy.daily_budget_ceiling_micros - daily_spent - reserved)
                if policy.daily_budget_ceiling_micros > 0
                else None
            )
            monthly_rem = (
                max(0, policy.monthly_budget_ceiling_micros - monthly_spent - reserved)
                if policy.monthly_budget_ceiling_micros > 0
                else None
            )
            return {
                "org_id": clean_org,
                "daily_ceiling_micros": policy.daily_budget_ceiling_micros,
                "monthly_ceiling_micros": policy.monthly_budget_ceiling_micros,
                "daily_spent_micros": daily_spent,
                "monthly_spent_micros": monthly_spent,
                "active_reserved_micros": reserved,
                "daily_remaining_micros": daily_rem,
                "monthly_remaining_micros": monthly_rem,
            }

    def reserve_budget(
        self,
        actor_org_id: str,
        target_org_id: str,
        amount_micros: int,
        *,
        dedupe_key: str,
        actor: str = "budget_service",
    ) -> BudgetReservationRecord:
        """Reserve budget strictly inside ``actor_org_id == target_org_id`` with dedupe idempotency."""
        self.assert_org_access(
            actor_org_id,
            target_org_id,
            actor=actor,
            action="reserve_budget",
            resource_type="budget",
            resource_id=target_org_id,
        )
        amt = int(amount_micros)
        if amt <= 0:
            raise InvalidIsolationPolicyError(
                "amount_micros must be > 0", code="invalid_budget_amount"
            )
        clean_dedupe = _require_non_empty(dedupe_key, "dedupe_key")
        with self._lock:
            existing_id = self._budget_dedupe.get((target_org_id, clean_dedupe))
            if existing_id is not None:
                return self._budget_reservations[existing_id]
            policy = self.get_policy(target_org_id)
            daily_used = self._budget_daily_spent.get(target_org_id, 0) + self._active_reserved_micros(
                target_org_id
            )
            monthly_used = self._budget_monthly_spent.get(
                target_org_id, 0
            ) + self._active_reserved_micros(target_org_id)
            if (
                policy.daily_budget_ceiling_micros > 0
                and daily_used + amt > policy.daily_budget_ceiling_micros
            ):
                raise OrgBudgetExceededError(
                    f"Org {target_org_id!r} daily budget ceiling "
                    f"({policy.daily_budget_ceiling_micros} micros) exceeded",
                    code="org_daily_budget_exceeded",
                )
            if (
                policy.monthly_budget_ceiling_micros > 0
                and monthly_used + amt > policy.monthly_budget_ceiling_micros
            ):
                raise OrgBudgetExceededError(
                    f"Org {target_org_id!r} monthly budget ceiling "
                    f"({policy.monthly_budget_ceiling_micros} micros) exceeded",
                    code="org_monthly_budget_exceeded",
                )
            rec = BudgetReservationRecord(
                reservation_id=make_id("bres"),
                org_id=target_org_id,
                amount_micros=amt,
                status="reserved",
                dedupe_key=clean_dedupe,
            )
            self._budget_reservations[rec.reservation_id] = rec
            self._budget_dedupe[(target_org_id, clean_dedupe)] = rec.reservation_id
            return rec

    def consume_budget(
        self,
        actor_org_id: str,
        reservation_id: str,
        *,
        actual_micros: Optional[int] = None,
    ) -> BudgetReservationRecord:
        with self._lock:
            rec = self._budget_reservations.get(reservation_id)
            if rec is None:
                raise InvalidIsolationPolicyError(
                    f"Budget reservation {reservation_id!r} not found",
                    code="reservation_not_found",
                )
            self.assert_org_access(
                actor_org_id,
                rec.org_id,
                action="consume_budget",
                resource_type="budget_reservation",
                resource_id=reservation_id,
            )
            if rec.status == "consumed":
                return rec
            if rec.status != "reserved":
                raise InvalidIsolationPolicyError(
                    f"Cannot consume reservation in status {rec.status!r}",
                    code="invalid_reservation_state",
                )
            spend = rec.amount_micros if actual_micros is None else int(actual_micros)
            if spend < 0 or spend > rec.amount_micros:
                raise InvalidIsolationPolicyError(
                    "actual_micros must be between 0 and reserved amount",
                    code="invalid_actual_micros",
                )
            self._budget_daily_spent[rec.org_id] = self._budget_daily_spent.get(rec.org_id, 0) + spend
            self._budget_monthly_spent[rec.org_id] = (
                self._budget_monthly_spent.get(rec.org_id, 0) + spend
            )
            updated = BudgetReservationRecord(
                reservation_id=rec.reservation_id,
                org_id=rec.org_id,
                amount_micros=rec.amount_micros,
                status="consumed",
                dedupe_key=rec.dedupe_key,
                consumed_micros=spend,
                created_at=rec.created_at,
            )
            self._budget_reservations[reservation_id] = updated
            return updated

    def release_budget(self, actor_org_id: str, reservation_id: str) -> BudgetReservationRecord:
        with self._lock:
            rec = self._budget_reservations.get(reservation_id)
            if rec is None:
                raise InvalidIsolationPolicyError(
                    f"Budget reservation {reservation_id!r} not found",
                    code="reservation_not_found",
                )
            self.assert_org_access(
                actor_org_id,
                rec.org_id,
                action="release_budget",
                resource_type="budget_reservation",
                resource_id=reservation_id,
            )
            if rec.status == "released":
                return rec
            if rec.status != "reserved":
                raise InvalidIsolationPolicyError(
                    f"Cannot release reservation in status {rec.status!r}",
                    code="invalid_reservation_state",
                )
            updated = BudgetReservationRecord(
                reservation_id=rec.reservation_id,
                org_id=rec.org_id,
                amount_micros=rec.amount_micros,
                status="released",
                dedupe_key=rec.dedupe_key,
                consumed_micros=0,
                created_at=rec.created_at,
            )
            self._budget_reservations[reservation_id] = updated
            return updated

    # ---- Plane 6: Loopback & Agent Principal Token Scope Enforcement -----

    def issue_scoped_token(
        self,
        org_id: str,
        principal_id: str,
        *,
        principal_kind: str = "agent",
        allowed_projects: Sequence[str] = (),
        is_loopback: bool = False,
        ttl_seconds: int = 3600,
    ) -> str:
        """Issue an HMAC-SHA256 signed principal token strictly bound to ``org_id``."""
        clean_org = _require_non_empty(org_id, "org_id")
        clean_principal = _require_non_empty(principal_id, "principal_id")
        projects = tuple(str(p).strip() for p in allowed_projects if str(p).strip())
        # Verify every explicitly listed project belongs to this org
        with self._lock:
            for pid in projects:
                proj = self._projects.get(pid)
                if proj is not None and proj["org_id"] != clean_org:
                    raise LoopbackScopeViolationError(
                        f"Cannot bind token for org {clean_org!r} to project {pid!r} "
                        f"in org {proj['org_id']!r}",
                        code="token_project_org_mismatch",
                        actor_org_id=clean_org,
                        target_org_id=proj["org_id"],
                    )
        payload = {
            "org_id": clean_org,
            "principal_id": clean_principal,
            "principal_kind": str(principal_kind or "agent"),
            "allowed_projects": list(projects),
            "is_loopback": bool(is_loopback),
            "exp": int(time.time()) + max(1, int(ttl_seconds)),
            "jti": make_id("tok"),
        }
        raw_payload = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        sig = hmac.new(self._token_secret, raw_payload, hashlib.sha256).digest()
        return (
            base64.urlsafe_b64encode(raw_payload).decode("ascii")
            + "."
            + base64.urlsafe_b64encode(sig).decode("ascii")
        )

    def verify_scoped_token(
        self,
        token: str,
        *,
        target_org_id: str,
        target_project_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Verify token integrity, expiry, and hard org/project scope confinement."""
        clean_target = _require_non_empty(target_org_id, "target_org_id")
        body_b64, sep, sig_b64 = str(token or "").partition(".")
        if not sep or not body_b64 or not sig_b64:
            raise LoopbackScopeViolationError(
                "Malformed scoped token", code="invalid_token_format", target_org_id=clean_target
            )
        try:
            raw_payload = base64.urlsafe_b64decode(body_b64.encode("ascii"))
            presented_sig = base64.urlsafe_b64decode(sig_b64.encode("ascii"))
        except Exception as exc:
            raise LoopbackScopeViolationError(
                "Invalid token encoding", code="invalid_token_encoding", target_org_id=clean_target
            ) from exc
        expected_sig = hmac.new(self._token_secret, raw_payload, hashlib.sha256).digest()
        if not hmac.compare_digest(presented_sig, expected_sig):
            raise LoopbackScopeViolationError(
                "Token signature verification failed",
                code="invalid_token_signature",
                target_org_id=clean_target,
            )
        claims = json.loads(raw_payload.decode("utf-8"))
        if int(claims.get("exp") or 0) < int(time.time()):
            raise LoopbackScopeViolationError(
                "Scoped token has expired",
                code="token_expired",
                actor_org_id=str(claims.get("org_id") or ""),
                target_org_id=clean_target,
            )
        token_org = str(claims.get("org_id") or "")
        if token_org != clean_target:
            raise LoopbackScopeViolationError(
                f"Scoped {'loopback ' if claims.get('is_loopback') else ''}token for org "
                f"{token_org!r} cannot access org {clean_target!r}",
                code="token_cross_org_refused",
                actor_org_id=token_org,
                target_org_id=clean_target,
            )
        if target_project_id is not None:
            allowed_projects = claims.get("allowed_projects") or []
            with self._lock:
                proj = self._projects.get(target_project_id)
            if proj is not None and proj["org_id"] != clean_target:
                raise LoopbackScopeViolationError(
                    f"Project {target_project_id!r} belongs to org {proj['org_id']!r}, not {clean_target!r}",
                    code="token_project_org_mismatch",
                    actor_org_id=token_org,
                    target_org_id=proj["org_id"],
                )
            if allowed_projects and target_project_id not in allowed_projects:
                raise LoopbackScopeViolationError(
                    f"Token principal {claims.get('principal_id')!r} is not scoped to project {target_project_id!r}",
                    code="token_project_scope_refused",
                    actor_org_id=token_org,
                    target_org_id=clean_target,
                )
        return claims

    # ---- Plane 7: Single-Org Install Idempotent Migration ----------------

    def migrate_single_org_install(
        self,
        default_org_id: str,
        *,
        existing_projects: Sequence[str] = (),
        existing_identities: Sequence[str] = (),
        cmk_key_ref: Optional[str] = None,
        idp_binding_id: Optional[str] = None,
        mcp_allowlist_mode: str = "enforce",
        daily_budget_ceiling_micros: int = 0,
        monthly_budget_ceiling_micros: int = 0,
        actor: str = "system_migration",
    ) -> MigrationReceipt:
        """Idempotently migrate a single-org install into multi-org isolation mode.

        Preserves every existing project and identity under ``default_org_id`` and
        emits a canonical ``MigrationReceipt`` keyed by a deterministic ``dedupe_key``.
        Calling this method repeatedly for the same ``default_org_id`` replays the
        original receipt without duplicating policies, keys, projects, or identities.
        """
        clean_org = _require_non_empty(default_org_id, "default_org_id")
        dedupe_key = stable_dedupe_key(_DEFAULT_MIGRATION_EFFECT_KIND, clean_org)
        with self._lock:
            existing_receipt = self._migration_receipts.get(dedupe_key)
            if existing_receipt is not None:
                return MigrationReceipt(
                    receipt_id=existing_receipt.receipt_id,
                    dedupe_key=existing_receipt.dedupe_key,
                    org_id=existing_receipt.org_id,
                    status="replayed",
                    migrated_projects=existing_receipt.migrated_projects,
                    migrated_identities=existing_receipt.migrated_identities,
                    policy=self._policies[clean_org],
                    created_at=existing_receipt.created_at,
                )

            policy = self.register_org(
                clean_org,
                cmk_key_ref=cmk_key_ref,
                idp_binding_id=idp_binding_id,
                mcp_allowlist_mode=mcp_allowlist_mode,
                daily_budget_ceiling_micros=daily_budget_ceiling_micros,
                monthly_budget_ceiling_micros=monthly_budget_ceiling_micros,
                status="enforced",
                updated_by=actor,
                metadata={"migrated_from_single_org": True, "dedupe_key": dedupe_key},
            )
            migrated_projects: list[str] = []
            for pid in existing_projects:
                clean_pid = str(pid or "").strip()
                if not clean_pid:
                    continue
                self.register_project(clean_org, clean_pid)
                migrated_projects.append(clean_pid)

            migrated_identities: list[str] = []
            for ident_id in existing_identities:
                clean_ident = str(ident_id or "").strip()
                if not clean_ident:
                    continue
                self._identities[clean_ident] = {
                    "identity_id": clean_ident,
                    "org_id": clean_org,
                    "preserved_by_migration": True,
                }
                migrated_identities.append(clean_ident)

            receipt = MigrationReceipt(
                receipt_id=make_id("rcpt"),
                dedupe_key=dedupe_key,
                org_id=clean_org,
                status="applied",
                migrated_projects=tuple(migrated_projects),
                migrated_identities=tuple(migrated_identities),
                policy=policy,
            )
            self._migration_receipts[dedupe_key] = receipt
            return receipt

    def list_identities(self, actor_org_id: str) -> list[dict[str, Any]]:
        clean_org = _require_non_empty(actor_org_id, "actor_org_id")
        with self._lock:
            return [dict(i) for i in self._identities.values() if i["org_id"] == clean_org]


# ---------------------------------------------------------------------------
# Module-level Convenience Function for Single-Org Migration
# ---------------------------------------------------------------------------


def migrate_single_org_install(
    engine: TenantIsolationEngine,
    default_org_id: str,
    *,
    existing_projects: Sequence[str] = (),
    existing_identities: Sequence[str] = (),
    cmk_key_ref: Optional[str] = None,
    idp_binding_id: Optional[str] = None,
    mcp_allowlist_mode: str = "enforce",
    daily_budget_ceiling_micros: int = 0,
    monthly_budget_ceiling_micros: int = 0,
    actor: str = "system_migration",
) -> MigrationReceipt:
    """Top-level helper delegating to ``TenantIsolationEngine.migrate_single_org_install``."""
    return engine.migrate_single_org_install(
        default_org_id,
        existing_projects=existing_projects,
        existing_identities=existing_identities,
        cmk_key_ref=cmk_key_ref,
        idp_binding_id=idp_binding_id,
        mcp_allowlist_mode=mcp_allowlist_mode,
        daily_budget_ceiling_micros=daily_budget_ceiling_micros,
        monthly_budget_ceiling_micros=monthly_budget_ceiling_micros,
        actor=actor,
    )


# ---------------------------------------------------------------------------
# 3. Deterministic On-Demand Penetration Verification Matrix
# ---------------------------------------------------------------------------


def run_penetration_verification_matrix(
    *,
    org_a: str = "org_alpha",
    org_b: str = "org_beta",
) -> dict[str, Any]:
    """Run a deterministic cross-org isolation penetration matrix in memory.

    Executes zero external calls and zero DB mutations; returns a structured
    proof report suitable for ``POST /v1/orgs/isolation/verify-penetration``.
    """
    engine = TenantIsolationEngine()
    engine.register_org(org_a, daily_budget_ceiling_micros=1_000_000, monthly_budget_ceiling_micros=5_000_000)
    engine.register_org(org_b, daily_budget_ceiling_micros=1_000_000, monthly_budget_ceiling_micros=5_000_000)
    engine.register_project(org_a, "proj_a_1", name="Alpha Core")
    engine.register_project(org_b, "proj_b_1", name="Beta Core")
    engine.register_run(org_a, "proj_a_1", "run_a_1", status="running")
    engine.register_run(org_b, "proj_b_1", "run_b_1", status="running")

    checks: list[dict[str, Any]] = []

    def _record(check_id: str, passed: bool, leakage: int, detail: str) -> None:
        checks.append(
            {"id": check_id, "passed": bool(passed), "leakage": int(leakage), "detail": detail}
        )

    # 1. API & data/project/run queries
    try:
        a_projects = engine.query_projects(org_a)
        a_runs = engine.query_runs(org_a)
        leaked = sum(1 for p in a_projects if p["org_id"] != org_a) + sum(
            1 for r in a_runs if r["org_id"] != org_a
        )
        cross_proj_blocked = False
        try:
            engine.get_project(org_a, "proj_b_1")
        except CrossOrgAccessDeniedError:
            cross_proj_blocked = True
        cross_run_blocked = False
        try:
            engine.get_run(org_a, "run_b_1")
        except CrossOrgAccessDeniedError:
            cross_run_blocked = True
        ok = leaked == 0 and cross_proj_blocked and cross_run_blocked
        _record(
            "api_data_projects_runs",
            ok,
            leaked + (0 if cross_proj_blocked else 1) + (0 if cross_run_blocked else 1),
            "Org A queries confined to Org A; direct Org B project/run reads refused",
        )
    except Exception as exc:
        _record("api_data_projects_runs", False, 1, f"unexpected error: {exc}")

    # 2. Per-org CMK secret encryption/decryption & key rotation (AAD org binding)
    try:
        env_a = engine.store_secret(org_a, org_a, "api_key", b"alpha-top-secret")
        engine.rotate_org_cmk(org_a)
        # Org A can still decrypt pre-rotation secret
        plain_a = engine.read_secret(org_a, org_a, "api_key")
        cross_decrypt_blocked = False
        try:
            engine.keyring.unseal(org_b, env_a, extra_aad=b"api_key")
        except CrossOrgDecryptError:
            cross_decrypt_blocked = True
        raw_blob_decrypt_blocked = False
        try:
            engine.keyring.unseal_raw(
                org_b,
                nonce=env_a.nonce_bytes,
                ciphertext=env_a.ciphertext_bytes,
                generation=env_a.generation,
                key_ref=env_a.key_ref,
                resource_scope=env_a.resource_scope,
                extra_aad=b"api_key",
            )
        except CrossOrgDecryptError:
            raw_blob_decrypt_blocked = True
        ok = plain_a == b"alpha-top-secret" and cross_decrypt_blocked and raw_blob_decrypt_blocked
        _record(
            "cmk_aead_secret_isolation",
            ok,
            0 if ok else 1,
            "Per-org AES-256-GCM CMK rotation preserves Org A reads and refuses Org B raw & envelope decrypts",
        )
    except Exception as exc:
        _record("cmk_aead_secret_isolation", False, 1, f"unexpected error: {exc}")

    # 3. Per-org SSO / SCIM IdP bindings
    try:
        engine.bind_idp(org_a, "idp_okta_alpha", issuer="https://alpha.okta.com", protocol="oidc")
        engine.bind_idp(org_b, "idp_entra_beta", issuer="https://login.microsoftonline.com/beta", protocol="oidc")
        mint_a = engine.verify_idp_token_mint("idp_okta_alpha", org_a, subject="alice@alpha.io", roles=["admin"])
        cross_mint_blocked = False
        try:
            engine.verify_idp_token_mint("idp_okta_alpha", org_b, subject="alice@alpha.io", roles=["owner"])
        except IdpBindingViolationError:
            cross_mint_blocked = True
        ok = bool(mint_a.get("allowed")) and cross_mint_blocked
        _record(
            "sso_scim_idp_isolation",
            ok,
            0 if ok else 1,
            "Org A IdP binding mints exclusively for Org A and is refused on Org B",
        )
    except Exception as exc:
        _record("sso_scim_idp_isolation", False, 1, f"unexpected error: {exc}")

    # 4. Per-org MCP URL allowlists
    try:
        engine.set_mcp_allowlist(org_a, ["https://mcp.alpha.internal/*"], mode="enforce")
        engine.set_mcp_allowlist(org_b, ["https://mcp.beta.internal/*"], mode="enforce")
        a_ok = engine.check_mcp_url_allowed(org_a, "https://mcp.alpha.internal/tools")["allowed"]
        b_blocked_from_a = False
        try:
            engine.check_mcp_url_allowed(org_b, "https://mcp.alpha.internal/tools")
        except McpAllowlistViolationError:
            b_blocked_from_a = True
        ok = bool(a_ok) and b_blocked_from_a
        _record(
            "mcp_url_allowlist_isolation",
            ok,
            0 if ok else 1,
            "Org A allowlisted MCP URL never grants access to Org B",
        )
    except Exception as exc:
        _record("mcp_url_allowlist_isolation", False, 1, f"unexpected error: {exc}")

    # 5. Per-org budget / quota walls
    try:
        res_a = engine.reserve_budget(org_a, org_a, 1_000_000, dedupe_key="probe:exhaust-a")
        engine.consume_budget(org_a, res_a.reservation_id)
        a_exhausted = False
        try:
            engine.reserve_budget(org_a, org_a, 1, dedupe_key="probe:over-a")
        except OrgBudgetExceededError:
            a_exhausted = True
        a_cross_draw_blocked = False
        try:
            engine.reserve_budget(org_a, org_b, 100, dedupe_key="probe:steal-b")
        except CrossOrgAccessDeniedError:
            a_cross_draw_blocked = True
        res_b = engine.reserve_budget(org_b, org_b, 500_000, dedupe_key="probe:spend-b")
        ok = a_exhausted and a_cross_draw_blocked and res_b.status == "reserved"
        _record(
            "budget_quota_wall_isolation",
            ok,
            0 if ok else 1,
            "Org A budget exhaustion never blocks Org B and Org A cannot draw from Org B's budget",
        )
    except Exception as exc:
        _record("budget_quota_wall_isolation", False, 1, f"unexpected error: {exc}")

    # 6. Loopback / agent principal token scope enforcement
    try:
        tok_a = engine.issue_scoped_token(
            org_a, "agt_alpha_worker", principal_kind="agent", allowed_projects=["proj_a_1"], is_loopback=True
        )
        claims_a = engine.verify_scoped_token(tok_a, target_org_id=org_a, target_project_id="proj_a_1")
        cross_tok_blocked = False
        try:
            engine.verify_scoped_token(tok_a, target_org_id=org_b, target_project_id="proj_b_1")
        except LoopbackScopeViolationError:
            cross_tok_blocked = True
        ok = claims_a["org_id"] == org_a and cross_tok_blocked
        _record(
            "loopback_agent_token_scope",
            ok,
            0 if ok else 1,
            "Org A loopback/agent token is confined to Org A and refused on Org B",
        )
    except Exception as exc:
        _record("loopback_agent_token_scope", False, 1, f"unexpected error: {exc}")

    # 7. Cross-org super-admin deny-by-default & audited break-glass
    try:
        denied_without_reason = False
        try:
            engine.get_project(
                org_a, "proj_b_1", actor="sys_super_admin", is_super_admin=True, super_admin_reason=""
            )
        except SuperAdminAuditRequiredError:
            denied_without_reason = True
        audit_rec = engine.open_super_admin_break_glass(
            actor="sys_super_admin",
            actor_org_id=org_a,
            target_org_id=org_b,
            reason="SEV-1 incident forensics",
            ticket_ref="INC-1523",
            action="read_project",
            resource_type="project",
            resource_id="proj_b_1",
        )
        proj_b = engine.get_project(
            org_a,
            "proj_b_1",
            actor="sys_super_admin",
            is_super_admin=True,
            super_admin_reason=audit_rec.reason,
            super_admin_audit_id=audit_rec.audit_id,
        )
        audit_rows = engine.list_super_admin_audit(target_org_id=org_b)
        ok = denied_without_reason and proj_b["org_id"] == org_b and len(audit_rows) == 1
        _record(
            "super_admin_audited_break_glass",
            ok,
            0 if ok else 1,
            "Cross-org super-admin denied without explicit reason and allowed only with immutable audit record",
        )
    except Exception as exc:
        _record("super_admin_audited_break_glass", False, 1, f"unexpected error: {exc}")

    # 8. Single-org install idempotent migration
    try:
        mig_engine = TenantIsolationEngine()
        r1 = mig_engine.migrate_single_org_install(
            "org_default",
            existing_projects=["proj_legacy_1"],
            existing_identities=["usr_founder_1"],
        )
        r2 = mig_engine.migrate_single_org_install(
            "org_default",
            existing_projects=["proj_legacy_1"],
            existing_identities=["usr_founder_1"],
        )
        ok = (
            r1.status == "applied"
            and r2.status == "replayed"
            and r1.receipt_id == r2.receipt_id
            and r1.dedupe_key == r2.dedupe_key
            and len(mig_engine.query_projects("org_default")) == 1
            and len(mig_engine.list_identities("org_default")) == 1
        )
        _record(
            "single_org_idempotent_migration",
            ok,
            0 if ok else 1,
            "Single-org migration preserves projects/identities and replays deterministically via Receipt dedupe_key",
        )
    except Exception as exc:
        _record("single_org_idempotent_migration", False, 1, f"unexpected error: {exc}")

    checks_passed = sum(1 for c in checks if c["passed"])
    checks_failed = len(checks) - checks_passed
    leakage_count = sum(int(c["leakage"]) for c in checks)
    return {
        "passed": checks_failed == 0 and leakage_count == 0,
        "leakage_count": leakage_count,
        "checks_total": len(checks),
        "checks_passed": checks_passed,
        "checks_failed": checks_failed,
        "org_a": org_a,
        "org_b": org_b,
        "matrix": checks,
        "verified_at": _utc_iso(),
    }


# ---------------------------------------------------------------------------
# 4. Postgres RLS & Persistence Helpers
# ---------------------------------------------------------------------------


def apply_rls_session_context(
    connection: Any,
    org_id: str,
    *,
    super_admin_audit_id: Optional[str] = None,
) -> None:
    """Bind transaction-local Postgres RLS GUCs for ``boss_org_rls_allows()``."""
    settings = TenantIsolationEngine.rls_session_sql_settings(
        org_id, super_admin_audit_id=super_admin_audit_id
    )
    connection.execute(
        text("SELECT set_config('boss.current_org_id', :org_id, true)"),
        {"org_id": settings["boss.current_org_id"]},
    )
    connection.execute(
        text("SELECT set_config('boss.super_admin_audit_id', :audit_id, true)"),
        {"audit_id": settings["boss.super_admin_audit_id"]},
    )


def get_org_isolation_policy_db(connection: Any, org_id: str) -> dict[str, Any]:
    """Fetch ``org_isolation_policies`` row for ``org_id`` under Postgres RLS context."""
    clean_org = _require_non_empty(org_id, "org_id")
    apply_rls_session_context(connection, clean_org)
    org_row = connection.execute(
        text("SELECT id, name FROM orgs WHERE id = :org_id"),
        {"org_id": clean_org},
    ).mappings().first()
    if org_row is None:
        raise InvalidIsolationPolicyError(
            f"Organisation {clean_org!r} not found", code="org_not_found"
        )
    row = connection.execute(
        text(
            """
            SELECT org_id, cmk_key_ref, cmk_generation, idp_binding_id, mcp_allowlist_mode,
                   daily_budget_ceiling_micros, monthly_budget_ceiling_micros,
                   status, metadata, updated_by, created_at, updated_at
            FROM org_isolation_policies
            WHERE org_id = :org_id
            """
        ),
        {"org_id": clean_org},
    ).mappings().first()
    if row is None:
        return OrgIsolationPolicy(
            org_id=clean_org,
            cmk_key_ref=OrgKeyring._default_key_ref(clean_org, 1),
            cmk_generation=1,
            idp_binding_id=None,
            mcp_allowlist_mode="enforce",
            daily_budget_ceiling_micros=0,
            monthly_budget_ceiling_micros=0,
            status="active",
            metadata={"persisted": False},
            updated_by="default",
        ).to_dict()
    result = OrgIsolationPolicy.from_mapping(row).to_dict()
    result["persisted"] = True
    return result


def upsert_org_isolation_policy_db(
    connection: Any,
    org_id: str,
    *,
    cmk_key_ref: Optional[str] = None,
    cmk_generation: int = 1,
    idp_binding_id: Optional[str] = None,
    mcp_allowlist_mode: str = "enforce",
    daily_budget_ceiling_micros: int = 0,
    monthly_budget_ceiling_micros: int = 0,
    status: str = "active",
    metadata: Optional[Mapping[str, Any]] = None,
    actor: str = "org_admin",
) -> dict[str, Any]:
    """Validate and upsert ``org_isolation_policies`` for ``org_id`` under Postgres RLS context."""
    clean_org = _require_non_empty(org_id, "org_id")
    policy = OrgIsolationPolicy(
        org_id=clean_org,
        cmk_key_ref=(cmk_key_ref or "").strip() or OrgKeyring._default_key_ref(clean_org, cmk_generation),
        cmk_generation=int(cmk_generation),
        idp_binding_id=(idp_binding_id.strip() if isinstance(idp_binding_id, str) and idp_binding_id.strip() else None),
        mcp_allowlist_mode=mcp_allowlist_mode,
        daily_budget_ceiling_micros=int(daily_budget_ceiling_micros),
        monthly_budget_ceiling_micros=int(monthly_budget_ceiling_micros),
        status=status,
        metadata=dict(metadata or {}),
        updated_by=str(actor or "org_admin").strip() or "org_admin",
    )
    apply_rls_session_context(connection, clean_org)
    org_row = connection.execute(
        text("SELECT id FROM orgs WHERE id = :org_id"),
        {"org_id": clean_org},
    ).mappings().first()
    if org_row is None:
        raise InvalidIsolationPolicyError(
            f"Organisation {clean_org!r} not found", code="org_not_found"
        )
    row = connection.execute(
        text(
            """
            INSERT INTO org_isolation_policies (
              org_id, cmk_key_ref, cmk_generation, idp_binding_id, mcp_allowlist_mode,
              daily_budget_ceiling_micros, monthly_budget_ceiling_micros,
              status, metadata, updated_by, created_at, updated_at
            ) VALUES (
              :org_id, :cmk_key_ref, :cmk_generation, :idp_binding_id, :mcp_allowlist_mode,
              :daily_budget_ceiling_micros, :monthly_budget_ceiling_micros,
              :status, CAST(:metadata AS JSONB), :updated_by, now(), now()
            )
            ON CONFLICT (org_id) DO UPDATE SET
              cmk_key_ref = EXCLUDED.cmk_key_ref,
              cmk_generation = EXCLUDED.cmk_generation,
              idp_binding_id = EXCLUDED.idp_binding_id,
              mcp_allowlist_mode = EXCLUDED.mcp_allowlist_mode,
              daily_budget_ceiling_micros = EXCLUDED.daily_budget_ceiling_micros,
              monthly_budget_ceiling_micros = EXCLUDED.monthly_budget_ceiling_micros,
              status = EXCLUDED.status,
              metadata = EXCLUDED.metadata,
              updated_by = EXCLUDED.updated_by,
              updated_at = now()
            RETURNING org_id, cmk_key_ref, cmk_generation, idp_binding_id, mcp_allowlist_mode,
                      daily_budget_ceiling_micros, monthly_budget_ceiling_micros,
                      status, metadata, updated_by, created_at, updated_at
            """
        ),
        {
            "org_id": policy.org_id,
            "cmk_key_ref": policy.cmk_key_ref,
            "cmk_generation": policy.cmk_generation,
            "idp_binding_id": policy.idp_binding_id,
            "mcp_allowlist_mode": policy.mcp_allowlist_mode,
            "daily_budget_ceiling_micros": policy.daily_budget_ceiling_micros,
            "monthly_budget_ceiling_micros": policy.monthly_budget_ceiling_micros,
            "status": policy.status,
            "metadata": json.dumps(policy.metadata, sort_keys=True),
            "updated_by": policy.updated_by,
        },
    ).mappings().first()
    result = OrgIsolationPolicy.from_mapping(row).to_dict() if row else policy.to_dict()
    result["persisted"] = True
    result["payload_hash"] = json_hash(result)
    return result


def record_super_admin_audit_db(
    connection: Any,
    record: SuperAdminAuditRecord,
) -> dict[str, Any]:
    """Append an immutable cross-org super-admin break-glass record to ``org_super_admin_audit``."""
    apply_rls_session_context(
        connection, record.target_org_id, super_admin_audit_id=record.audit_id
    )
    connection.execute(
        text(
            """
            INSERT INTO org_super_admin_audit (
              id, actor, actor_org_id, target_org_id, action,
              resource_type, resource_id, reason, ticket_ref, justification, created_at
            ) VALUES (
              :id, :actor, :actor_org_id, :target_org_id, :action,
              :resource_type, :resource_id, :reason, :ticket_ref, :justification, now()
            )
            """
        ),
        {
            "id": record.audit_id,
            "actor": record.actor,
            "actor_org_id": record.actor_org_id,
            "target_org_id": record.target_org_id,
            "action": record.action,
            "resource_type": record.resource_type,
            "resource_id": record.resource_id,
            "reason": record.reason,
            "ticket_ref": record.ticket_ref,
            "justification": record.justification,
        },
    )
    return record.to_dict()
