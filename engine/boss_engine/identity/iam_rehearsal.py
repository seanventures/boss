"""Okta & Microsoft Entra ID OIDC + SCIM Group-to-BOSS-Role Rehearsal Harness (BOSSAPP-1549).

Provides a deterministic, self-contained, cryptographically real (ephemeral RS256 JWK + PyJWT)
rehearsal engine proving end-to-end enterprise IAM correctness for both Okta and Microsoft Entra ID:

1. OIDC discovery & strict issuer validation:
   - Okta: validates HTTPS org or ``/oauth2/{id}`` issuer via ``sso_oidc.okta_issuer`` (refuses
     ``-admin`` console URLs and plain HTTP).
   - Microsoft Entra ID: enforces pinned tenant issuer
     ``https://login.microsoftonline.com/{tenant_id}/v2.0`` and matching ``tid`` claim (refuses
     multi-tenant ``common``/``organizations`` and cross-tenant tokens).
2. ID token verification & claim extraction:
   - Asymmetric-only algorithms (``sso_oidc.SAFE_ALGS``; refuses ``none`` and ``HS*``).
   - Validates signature against discovery JWKS, ``iss``, ``aud``, ``nonce``, ``exp``/``iat``/``nbf``.
   - Okta claims: ``sub``, ``email``, ``groups`` (display names).
   - Entra ID claims: ``oid``/``sub``, ``preferred_username``, ``tid``, ``groups`` (GUIDs) resolved
     via explicit GUID-to-display-name mapping or SCIM-synced group ``externalId``.
3. SCIM 2.0 lifecycle (RFC 7643/7644 subset aligned with ``boss_engine.identity.scim``):
   - ``POST /Users``, ``PUT /Users/{id}``, ``PATCH /Users/{id}``, ``POST /Groups``,
     ``PATCH /Groups/{id}`` (add/remove members in both Okta and Entra PATCH shapes).
   - Refuses direct ``roles``/``entitlements`` injection via SCIM (``FORBIDDEN_ATTRIBUTES``).
   - **Deprovisioning (``active: false``)** immediately revokes ALL BOSS role bindings and ALL
     active sessions.
4. Group-to-BOSS-role mapping & fail-closed boundaries:
   - ``BOSS-Owners`` -> ``owner``, ``BOSS-Admins`` -> ``admin``, ``BOSS-Operators`` -> ``operator``,
     ``BOSS-Auditors`` -> ``auditor``, ``BOSS-Viewers`` -> ``viewer``.
   - Unmapped groups / unknown GUIDs grant ZERO roles (fail-closed, zero privilege escalation).
   - Strict tenant/org confinement: cross-org operations are refused fail-closed.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal, Mapping, Optional, Sequence
from urllib.parse import urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from .catalogue import HUMAN_ROLES
from .scim import (
    FORBIDDEN_ATTRIBUTES,
    GROUP_SCHEMA,
    PATCH_SCHEMA,
    USER_SCHEMA,
    ScimError,
)
from .sso_oidc import (
    CLOCK_SKEW_SECONDS,
    SAFE_ALGS,
    SsoError,
    issuers_match,
    normalize_issuer,
    okta_issuer,
)

# -------------------------------------------------------------------------------------------------
# Canonical Group -> BOSS Role Mapping
# -------------------------------------------------------------------------------------------------

CANONICAL_GROUP_ROLE_MAP: dict[str, str] = {
    "BOSS-Owners": "owner",
    "BOSS-Admins": "admin",
    "BOSS-Operators": "operator",
    "BOSS-Auditors": "auditor",
    "BOSS-Viewers": "viewer",
}

DEFAULT_ENTRA_GROUP_GUID_MAP: dict[str, str] = {
    "00000000-0000-4000-8000-000000000001": "BOSS-Owners",
    "00000000-0000-4000-8000-000000000002": "BOSS-Admins",
    "00000000-0000-4000-8000-000000000003": "BOSS-Operators",
    "00000000-0000-4000-8000-000000000004": "BOSS-Auditors",
    "00000000-0000-4000-8000-000000000005": "BOSS-Viewers",
}

_ENTRA_TENANT_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_DISALLOWED_ENTRA_TENANTS = frozenset({"common", "organizations", "consumers"})


class TenantConfinementError(PermissionError):
    """Raised when an IAM/SCIM operation attempts to cross tenant/org boundaries."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stable_id(prefix: str, seed: str) -> str:
    return f"{prefix}_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:16]}"


def entra_issuer(tenant_id: str) -> str:
    """Strict Microsoft Entra ID v2.0 single-tenant issuer validation."""
    tid = str(tenant_id or "").strip()
    if not tid or tid.lower() in _DISALLOWED_ENTRA_TENANTS:
        raise ValueError(
            "Entra ID tenant_id must be a pinned tenant GUID (multi-tenant 'common'/'organizations' refused)"
        )
    if not _ENTRA_TENANT_RE.match(tid):
        raise ValueError(f"Entra ID tenant_id must be a valid GUID, got {tid!r}")
    return f"https://login.microsoftonline.com/{tid.lower()}/v2.0"


def resolve_boss_roles(
    groups: Sequence[str],
    *,
    group_guid_map: Optional[Mapping[str, str]] = None,
    group_role_map: Optional[Mapping[str, str]] = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Map IdP group names or Entra group GUIDs to built-in BOSS roles (fail-closed).

    Returns ``(mapped_roles, unmapped_groups)``. Unmapped groups NEVER grant any role.
    """
    role_map = dict(CANONICAL_GROUP_ROLE_MAP if group_role_map is None else group_role_map)
    for role in role_map.values():
        if role not in HUMAN_ROLES:
            raise ValueError(f"Invalid BOSS role target {role!r}; must be in {HUMAN_ROLES}")

    guid_lookup = {str(k).lower(): str(v) for k, v in (group_guid_map or {}).items()}
    roles_found: list[str] = []
    unmapped: list[str] = []

    for raw_group in groups:
        token = str(raw_group or "").strip()
        if not token:
            continue
        display_name = guid_lookup.get(token.lower(), token)
        mapped = role_map.get(display_name)
        if mapped is not None:
            if mapped not in roles_found:
                roles_found.append(mapped)
        else:
            if token not in unmapped:
                unmapped.append(token)

    # Return in deterministic canonical HUMAN_ROLES order
    ordered_roles = tuple(r for r in HUMAN_ROLES if r in roles_found)
    return ordered_roles, tuple(unmapped)


# -------------------------------------------------------------------------------------------------
# OIDC Discovery + Cryptographic ID Token Verification
# -------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class OidcProviderFixture:
    """Ephemeral RS256 OIDC IdP fixture for deterministic cryptographic rehearsal."""

    provider: Literal["okta", "entra"]
    issuer: str
    client_id: str
    kid: str
    private_key: Any = field(repr=False)
    jwks: dict[str, Any]
    discovery_document: dict[str, Any]
    tenant_id: Optional[str] = None

    @classmethod
    def create(
        cls,
        *,
        provider: Literal["okta", "entra"],
        issuer: str,
        client_id: str,
        tenant_id: Optional[str] = None,
    ) -> "OidcProviderFixture":
        if provider == "okta":
            norm_issuer = okta_issuer(issuer)
            norm_tid = None
        else:
            if not tenant_id:
                raise ValueError("Entra ID fixture requires tenant_id")
            expected = entra_issuer(tenant_id)
            norm_issuer = normalize_issuer(issuer)
            if not issuers_match(norm_issuer, expected):
                raise ValueError(
                    f"Entra issuer {issuer!r} does not match pinned tenant issuer {expected!r}"
                )
            norm_tid = tenant_id.lower()

        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        kid = _stable_id(f"{provider}_kid", f"{norm_issuer}:{client_id}")
        algo = jwt.algorithms.RSAAlgorithm(jwt.algorithms.RSAAlgorithm.SHA256)
        pub_jwk = json.loads(algo.to_jwk(private_key.public_key()))
        pub_jwk.update({"use": "sig", "alg": "RS256", "kid": kid})
        jwks = {"keys": [pub_jwk]}

        base = norm_issuer.rstrip("/")
        if provider == "okta":
            discovery = {
                "issuer": norm_issuer,
                "authorization_endpoint": f"{base}/v1/authorize",
                "token_endpoint": f"{base}/v1/token",
                "userinfo_endpoint": f"{base}/v1/userinfo",
                "jwks_uri": f"{base}/v1/keys",
                "end_session_endpoint": f"{base}/v1/logout",
                "id_token_signing_alg_values_supported": ["RS256"],
            }
        else:
            tid = norm_tid or ""
            discovery = {
                "issuer": norm_issuer,
                "authorization_endpoint": f"https://login.microsoftonline.com/{tid}/oauth2/v2.0/authorize",
                "token_endpoint": f"https://login.microsoftonline.com/{tid}/oauth2/v2.0/token",
                "userinfo_endpoint": "https://graph.microsoft.com/oidc/userinfo",
                "jwks_uri": f"https://login.microsoftonline.com/{tid}/discovery/v2.0/keys",
                "end_session_endpoint": f"https://login.microsoftonline.com/{tid}/oauth2/v2.0/logout",
                "id_token_signing_alg_values_supported": ["RS256"],
            }

        return cls(
            provider=provider,
            issuer=norm_issuer,
            client_id=client_id,
            kid=kid,
            private_key=private_key,
            jwks=jwks,
            discovery_document=discovery,
            tenant_id=norm_tid,
        )

    def sign_id_token(
        self,
        claims: Mapping[str, Any],
        *,
        algorithm: str = "RS256",
        kid: Optional[str] = None,
    ) -> str:
        hdr = {"kid": self.kid if kid is None else kid}
        return jwt.encode(dict(claims), self.private_key, algorithm=algorithm, headers=hdr)


@dataclass(frozen=True)
class VerifiedOidcIdentity:
    provider: Literal["okta", "entra"]
    issuer: str
    subject: str
    email: str
    oid: Optional[str]
    tenant_id: Optional[str]
    raw_groups: tuple[str, ...]
    resolved_roles: tuple[str, ...]
    unmapped_groups: tuple[str, ...]
    nonce_verified: bool
    audience_verified: bool
    issuer_verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "issuer": self.issuer,
            "subject": self.subject,
            "email": self.email,
            "oid": self.oid,
            "tenant_id": self.tenant_id,
            "raw_groups": list(self.raw_groups),
            "resolved_roles": list(self.resolved_roles),
            "unmapped_groups": list(self.unmapped_groups),
            "nonce_verified": self.nonce_verified,
            "audience_verified": self.audience_verified,
            "issuer_verified": self.issuer_verified,
        }


def validate_oidc_discovery(
    discovery_doc: Mapping[str, Any],
    *,
    provider: Literal["okta", "entra"],
    expected_issuer: str,
    expected_tenant_id: Optional[str] = None,
) -> dict[str, Any]:
    """Validate an OIDC discovery document fail-closed."""
    doc_issuer = str(discovery_doc.get("issuer") or "").strip()
    if provider == "okta":
        okta_issuer(expected_issuer)
        okta_issuer(doc_issuer)
    else:
        if not expected_tenant_id:
            raise SsoError("entra_tenant_required")
        pinned = entra_issuer(expected_tenant_id)
        if not issuers_match(expected_issuer, pinned):
            raise SsoError("entra_issuer_not_pinned_to_tenant")

    if not issuers_match(doc_issuer, expected_issuer):
        raise SsoError("discovery_issuer_mismatch")

    for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        endpoint = str(discovery_doc.get(key) or "").strip()
        parsed = urlsplit(endpoint)
        if parsed.scheme != "https" or not parsed.hostname:
            raise SsoError(f"discovery_insecure_{key}")
    return dict(discovery_doc)


def verify_oidc_id_token(
    id_token: str,
    *,
    provider: Literal["okta", "entra"],
    expected_issuer: str,
    client_id: str,
    expected_nonce: str,
    jwks: Mapping[str, Any],
    expected_tenant_id: Optional[str] = None,
    group_guid_map: Optional[Mapping[str, str]] = None,
    allowed_algs: Sequence[str] = ("RS256", "ES256"),
    now: Optional[int] = None,
) -> VerifiedOidcIdentity:
    """Cryptographically verify an Okta or Entra ID token and extract BOSS identity claims."""
    if not isinstance(id_token, str) or id_token.count(".") != 2:
        raise SsoError("id_token_missing")
    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.PyJWTError:
        raise SsoError("id_token_invalid") from None

    alg = str(header.get("alg") or "")
    permitted = SAFE_ALGS.intersection(allowed_algs)
    if alg not in permitted:
        raise SsoError("alg_not_allowed")

    kid = header.get("kid")
    keys = jwks.get("keys") if isinstance(jwks.get("keys"), list) else []
    jwk_dict = next((k for k in keys if isinstance(k, dict) and k.get("kid") == kid), None)
    if jwk_dict is None:
        raise SsoError("jwks_key_not_found")
    key_obj = jwt.PyJWK.from_dict(jwk_dict).key

    try:
        claims = jwt.decode(
            id_token,
            key_obj,
            algorithms=[alg],
            audience=client_id,
            leeway=CLOCK_SKEW_SECONDS,
            options={
                "require": ["exp", "iat", "iss", "aud", "sub"],
                "verify_iss": False,
                "verify_nbf": True,
            },
        )
    except jwt.InvalidAudienceError:
        raise SsoError("audience_mismatch") from None
    except jwt.ExpiredSignatureError:
        raise SsoError("id_token_expired") from None
    except jwt.PyJWTError:
        raise SsoError("id_token_invalid") from None

    if now is not None:
        exp = claims.get("exp")
        if isinstance(exp, (int, float)) and now > exp + CLOCK_SKEW_SECONDS:
            raise SsoError("id_token_expired")

    token_iss = claims.get("iss")
    if not isinstance(token_iss, str) or not issuers_match(token_iss, expected_issuer):
        raise SsoError("issuer_mismatch")

    if not expected_nonce or not hmac.compare_digest(
        str(claims.get("nonce") or ""), expected_nonce
    ):
        raise SsoError("nonce_mismatch")

    aud = claims.get("aud")
    audiences = aud if isinstance(aud, list) else [aud]
    azp = claims.get("azp")
    if len(audiences) > 1 and azp is None:
        raise SsoError("azp_missing")
    if azp is not None and azp != client_id:
        raise SsoError("azp_mismatch")

    raw_groups_claim = claims.get("groups")
    raw_groups = (
        tuple(str(g) for g in raw_groups_claim if str(g).strip())
        if isinstance(raw_groups_claim, list)
        else ()
    )

    if provider == "entra":
        if not expected_tenant_id:
            raise SsoError("entra_tenant_required")
        expected_iss = entra_issuer(expected_tenant_id)
        if not issuers_match(token_iss, expected_iss):
            raise SsoError("entra_issuer_mismatch")
        token_tid = str(claims.get("tid") or "").strip().lower()
        if not token_tid or not hmac.compare_digest(token_tid, expected_tenant_id.lower()):
            raise SsoError("entra_tenant_mismatch")
        oid = str(claims.get("oid") or "").strip()
        subject = oid or str(claims["sub"]).strip()
        email = str(
            claims.get("preferred_username") or claims.get("email") or claims.get("upn") or ""
        ).strip()
        if not email:
            raise SsoError("entra_preferred_username_missing")
        roles, unmapped = resolve_boss_roles(raw_groups, group_guid_map=group_guid_map)
        return VerifiedOidcIdentity(
            provider="entra",
            issuer=normalize_issuer(token_iss),
            subject=subject,
            email=email,
            oid=oid or None,
            tenant_id=token_tid,
            raw_groups=raw_groups,
            resolved_roles=roles,
            unmapped_groups=unmapped,
            nonce_verified=True,
            audience_verified=True,
            issuer_verified=True,
        )

    # Okta
    okta_issuer(token_iss)
    subject = str(claims["sub"]).strip()
    email = str(claims.get("email") or "").strip()
    if not email:
        raise SsoError("okta_email_missing")
    roles, unmapped = resolve_boss_roles(raw_groups)
    return VerifiedOidcIdentity(
        provider="okta",
        issuer=normalize_issuer(token_iss),
        subject=subject,
        email=email,
        oid=None,
        tenant_id=None,
        raw_groups=raw_groups,
        resolved_roles=roles,
        unmapped_groups=unmapped,
        nonce_verified=True,
        audience_verified=True,
        issuer_verified=True,
    )


# -------------------------------------------------------------------------------------------------
# Deterministic SCIM 2.0 Directory + Role Binding + Session Revocation Simulator
# -------------------------------------------------------------------------------------------------

@dataclass
class RehearsalUser:
    id: str
    org_id: str
    email: str
    display_name: str
    external_id: Optional[str]
    active: bool = True
    status: Literal["active", "pending", "disabled"] = "pending"
    given_name: Optional[str] = None
    family_name: Optional[str] = None


@dataclass
class RehearsalGroup:
    id: str
    org_id: str
    display_name: str
    external_id: Optional[str]
    members: set[str] = field(default_factory=set)


@dataclass
class RehearsalSession:
    session_id: str
    org_id: str
    user_id: str
    issuer: str
    subject: str
    revoked: bool = False
    revoked_reason: Optional[str] = None


class ScimRehearsalDirectory:
    """Tenant-confined SCIM 2.0 directory + group-to-BOSS-role binder + session registry.

    Implements RFC 7643/7644 endpoints (``POST /Users``, ``PUT/PATCH /Users/{id}``,
    ``POST /Groups``, ``PATCH /Groups/{id}``, ``DELETE /Users/{id}``) with exact BOSS security
    invariants:
    - Refuses SCIM ``roles``/``entitlements`` injection (400).
    - Maps SCIM group displayName (or Entra GUID ``externalId``) to canonical BOSS roles,
      fail-closed on unmapped groups.
    - Deprovisioning (``active: false``) immediately revokes ALL role bindings & active sessions.
    - Confines every operation strictly to ``self.org_id``.
    """

    def __init__(
        self,
        *,
        org_id: str,
        provider: Literal["okta", "entra"],
        group_guid_map: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.org_id = org_id
        self.provider = provider
        self.group_guid_map: dict[str, str] = {
            str(k).lower(): str(v) for k, v in (group_guid_map or {}).items()
        }
        self._users: dict[str, RehearsalUser] = {}
        self._groups: dict[str, RehearsalGroup] = {}
        self._role_bindings: dict[str, set[str]] = {}
        self._sessions: dict[str, RehearsalSession] = {}
        self.audit_events: list[dict[str, Any]] = []
        self._seq = 0

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self.provider}_{self._seq:04d}"

    def _audit(
        self,
        event_type: str,
        *,
        outcome: str = "success",
        target_id: Optional[str] = None,
        details: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.audit_events.append(
            {
                "event_type": event_type,
                "org_id": self.org_id,
                "provider": self.provider,
                "outcome": outcome,
                "target_id": target_id,
                "details": dict(details or {}),
                "timestamp": _now_iso(),
            }
        )

    def _enforce_org(self, org_id: str, action: str) -> None:
        if org_id != self.org_id:
            self._audit(
                "iam.tenant_confinement_refused",
                outcome="refused",
                details={"action": action, "requested_org_id": org_id},
            )
            raise TenantConfinementError(
                f"SCIM cross-org access refused: expected {self.org_id!r}, got {org_id!r}"
            )

    def _refuse_forbidden(self, payload: Mapping[str, Any]) -> None:
        for key in payload:
            if str(key).lower() in FORBIDDEN_ATTRIBUTES:
                self._audit(
                    "scim.forbidden_attribute_refused",
                    outcome="refused",
                    details={"attribute": str(key)},
                )
                raise ScimError(
                    400,
                    f"SCIM cannot set {key}: access roles are bound via BOSS group mappings",
                    "invalidValue",
                )

    def _recompute_role_bindings(self, user_id: str) -> tuple[str, ...]:
        user = self._users.get(user_id)
        if user is None or not user.active or user.status == "disabled":
            self._role_bindings[user_id] = set()
            return ()
        member_groups: list[str] = []
        for grp in self._groups.values():
            if user_id in grp.members:
                # Prefer canonical display_name; fall back to Entra GUID external_id
                member_groups.append(grp.display_name)
                if grp.external_id:
                    member_groups.append(grp.external_id)
        roles, unmapped = resolve_boss_roles(
            member_groups, group_guid_map=self.group_guid_map
        )
        self._role_bindings[user_id] = set(roles)
        if unmapped:
            self._audit(
                "iam.unmapped_groups_ignored",
                outcome="info",
                target_id=user_id,
                details={"unmapped_groups": list(unmapped)},
            )
        return roles

    def _revoke_user_access(self, user: RehearsalUser, *, reason: str) -> int:
        user.active = False
        user.status = "disabled"
        revoked_roles = sorted(self._role_bindings.get(user.id, set()))
        self._role_bindings[user.id] = set()
        revoked_sessions = 0
        for sess in self._sessions.values():
            if sess.user_id == user.id and not sess.revoked:
                sess.revoked = True
                sess.revoked_reason = reason
                revoked_sessions += 1
        self._audit(
            "scim.user.deactivated",
            target_id=user.id,
            details={
                "reason": reason,
                "revoked_roles": revoked_roles,
                "revoked_sessions": revoked_sessions,
            },
        )
        return revoked_sessions

    def _user_resource(self, user: RehearsalUser) -> dict[str, Any]:
        name: dict[str, Any] = {"formatted": user.display_name}
        if user.given_name:
            name["givenName"] = user.given_name
        if user.family_name:
            name["familyName"] = user.family_name
        out: dict[str, Any] = {
            "schemas": [USER_SCHEMA],
            "id": user.id,
            "userName": user.email,
            "displayName": user.display_name,
            "name": name,
            "emails": [{"value": user.email, "primary": True, "type": "work"}],
            "active": user.active,
            "meta": {"resourceType": "User", "location": f"/scim/v2/Users/{user.id}"},
        }
        if user.external_id:
            out["externalId"] = user.external_id
        return out

    def _group_resource(self, grp: RehearsalGroup) -> dict[str, Any]:
        return {
            "schemas": [GROUP_SCHEMA],
            "id": grp.id,
            "displayName": grp.display_name,
            "externalId": grp.external_id,
            "members": [
                {"value": uid, "display": self._users[uid].display_name}
                for uid in sorted(grp.members)
                if uid in self._users
            ],
            "meta": {"resourceType": "Group", "location": f"/scim/v2/Groups/{grp.id}"},
        }

    # -- Sessions ---------------------------------------------------------------------------------

    def create_session(
        self, org_id: str, user_id: str, *, issuer: str, subject: str
    ) -> RehearsalSession:
        self._enforce_org(org_id, "create_session")
        user = self._users.get(user_id)
        if user is None:
            raise ScimError(404, "user not found")
        if not user.active or user.status == "disabled":
            raise PermissionError("cannot create session for deactivated user")
        user.status = "active"
        sess = RehearsalSession(
            session_id=self._next_id("sess"),
            org_id=org_id,
            user_id=user_id,
            issuer=issuer,
            subject=subject,
        )
        self._sessions[sess.session_id] = sess
        self._audit(
            "oidc.session.created",
            target_id=user_id,
            details={"session_id": sess.session_id, "issuer": issuer},
        )
        return sess

    def active_sessions(self, org_id: str, user_id: str) -> list[RehearsalSession]:
        self._enforce_org(org_id, "active_sessions")
        return [
            s
            for s in self._sessions.values()
            if s.org_id == org_id and s.user_id == user_id and not s.revoked
        ]

    def effective_roles(self, org_id: str, user_id: str) -> tuple[str, ...]:
        self._enforce_org(org_id, "effective_roles")
        user = self._users.get(user_id)
        if user is None or not user.active or user.status == "disabled":
            return ()
        bound = self._role_bindings.get(user_id, set())
        return tuple(r for r in HUMAN_ROLES if r in bound)

    # -- SCIM 2.0 /Users --------------------------------------------------------------------------

    def post_user(self, org_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """SCIM 2.0 ``POST /scim/v2/Users``."""
        self._enforce_org(org_id, "POST /Users")
        self._refuse_forbidden(payload)
        emails = payload.get("emails") or []
        email = ""
        if isinstance(emails, list):
            for entry in emails:
                if isinstance(entry, dict) and entry.get("value"):
                    email = str(entry["value"]).strip()
                    if entry.get("primary"):
                        break
        email = email or str(payload.get("userName") or "").strip()
        if "@" not in email:
            raise ScimError(400, "valid email/userName required", "invalidValue")

        name = payload.get("name") if isinstance(payload.get("name"), dict) else {}
        display_name = (
            str(payload.get("displayName") or "").strip()
            or str(name.get("formatted") or "").strip()
            or " ".join(
                str(name[k]) for k in ("givenName", "familyName") if name.get(k)
            ).strip()
            or email
        )
        active = bool(payload.get("active", True))
        user = RehearsalUser(
            id=self._next_id("usr"),
            org_id=org_id,
            email=email,
            display_name=display_name,
            external_id=str(payload.get("externalId")).strip() if payload.get("externalId") else None,
            active=active,
            status="pending" if active else "disabled",
            given_name=str(name["givenName"]) if name.get("givenName") else None,
            family_name=str(name["familyName"]) if name.get("familyName") else None,
        )
        self._users[user.id] = user
        self._role_bindings[user.id] = set()
        self._audit("scim.user.created", target_id=user.id, details={"email": email})
        if not active:
            self._revoke_user_access(user, reason="scim create active=false")
        return self._user_resource(user)

    def put_user(
        self, org_id: str, user_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        """SCIM 2.0 ``PUT /scim/v2/Users/{id}``."""
        self._enforce_org(org_id, "PUT /Users/{id}")
        self._refuse_forbidden(payload)
        user = self._users.get(user_id)
        if user is None or user.org_id != org_id:
            raise ScimError(404, "user not found")
        if payload.get("displayName"):
            user.display_name = str(payload["displayName"]).strip()
        if payload.get("userName"):
            user.email = str(payload["userName"]).strip()
        if "externalId" in payload:
            user.external_id = str(payload["externalId"]).strip() if payload["externalId"] else None
        if "active" in payload:
            if not isinstance(payload["active"], bool):
                raise ScimError(400, "active must be boolean", "invalidValue")
            if not payload["active"]:
                self._revoke_user_access(user, reason="scim PUT active=false")
            else:
                user.active = True
                user.status = "active"
                self._recompute_role_bindings(user.id)
        self._audit("scim.user.replaced", target_id=user.id)
        return self._user_resource(user)

    def patch_user(
        self, org_id: str, user_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        """SCIM 2.0 ``PATCH /scim/v2/Users/{id}`` (Okta & Entra PatchOp shapes)."""
        self._enforce_org(org_id, "PATCH /Users/{id}")
        user = self._users.get(user_id)
        if user is None or user.org_id != org_id:
            raise ScimError(404, "user not found")

        ops = payload.get("Operations") or payload.get("operations")
        if not isinstance(ops, list) or not ops:
            raise ScimError(400, "PatchOp requires Operations", "invalidSyntax")

        for op in ops:
            if not isinstance(op, dict):
                continue
            kind = str(op.get("op") or "").lower()
            if kind not in ("replace", "add"):
                raise ScimError(400, f"unsupported user patch op {kind!r}", "invalidSyntax")
            path = str(op.get("path") or "").strip()
            value = op.get("value")
            if path:
                root = path.split(".", 1)[0].split("[", 1)[0].lower()
                if root in FORBIDDEN_ATTRIBUTES:
                    self._refuse_forbidden({path: value})
                updates = {root: value}
            elif isinstance(value, dict):
                self._refuse_forbidden(value)
                updates = {str(k).lower(): v for k, v in value.items()}
            else:
                raise ScimError(400, "patch op requires path or dict value", "invalidSyntax")

            if "displayname" in updates and updates["displayname"]:
                user.display_name = str(updates["displayname"]).strip()
            if "username" in updates and updates["username"]:
                user.email = str(updates["username"]).strip()
            if "active" in updates:
                raw_active = updates["active"]
                if isinstance(raw_active, str):
                    active_val = raw_active.strip().lower() == "true"
                elif isinstance(raw_active, bool):
                    active_val = raw_active
                else:
                    raise ScimError(400, "active must be boolean", "invalidValue")
                if not active_val:
                    self._revoke_user_access(user, reason="scim PATCH active=false")
                else:
                    user.active = True
                    user.status = "active"
                    self._recompute_role_bindings(user.id)

        self._audit("scim.user.patched", target_id=user.id)
        return self._user_resource(user)

    # -- SCIM 2.0 /Groups -------------------------------------------------------------------------

    def post_group(self, org_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """SCIM 2.0 ``POST /scim/v2/Groups``."""
        self._enforce_org(org_id, "POST /Groups")
        self._refuse_forbidden(payload)
        name = str(payload.get("displayName") or "").strip()
        if not name:
            raise ScimError(400, "displayName is required", "invalidValue")
        ext_id = str(payload.get("externalId")).strip() if payload.get("externalId") else None
        members_raw = payload.get("members") or []
        member_ids: set[str] = set()
        for entry in members_raw:
            if isinstance(entry, dict) and entry.get("value"):
                uid = str(entry["value"])
                if uid not in self._users or self._users[uid].org_id != org_id:
                    raise ScimError(400, f"unknown member id {uid!r}", "invalidValue")
                member_ids.add(uid)

        grp = RehearsalGroup(
            id=self._next_id("grp"),
            org_id=org_id,
            display_name=name,
            external_id=ext_id,
            members=member_ids,
        )
        self._groups[grp.id] = grp
        if ext_id and name in CANONICAL_GROUP_ROLE_MAP:
            self.group_guid_map.setdefault(ext_id.lower(), name)
        for uid in member_ids:
            self._recompute_role_bindings(uid)
        self._audit(
            "scim.group.created",
            target_id=grp.id,
            details={"displayName": name, "externalId": ext_id, "member_count": len(member_ids)},
        )
        return self._group_resource(grp)

    def patch_group(
        self, org_id: str, group_id: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        """SCIM 2.0 ``PATCH /scim/v2/Groups/{id}`` (add/remove/replace members in Okta & Entra shapes)."""
        self._enforce_org(org_id, "PATCH /Groups/{id}")
        grp = self._groups.get(group_id)
        if grp is None or grp.org_id != org_id:
            raise ScimError(404, "group not found")

        ops = payload.get("Operations") or payload.get("operations")
        if not isinstance(ops, list) or not ops:
            raise ScimError(400, "PatchOp requires Operations", "invalidSyntax")

        touched_users: set[str] = set()
        for op in ops:
            if not isinstance(op, dict):
                continue
            kind = str(op.get("op") or "").lower()
            path = str(op.get("path") or "").strip()
            value = op.get("value")
            root = path.split("[", 1)[0].split(".", 1)[0].lower()
            if root in FORBIDDEN_ATTRIBUTES or (
                isinstance(value, dict)
                and any(str(k).lower() in FORBIDDEN_ATTRIBUTES for k in value)
            ):
                raise ScimError(400, "SCIM cannot assign roles directly", "invalidValue")

            if root == "members" and kind == "add":
                entries = value if isinstance(value, list) else ([value] if isinstance(value, dict) else [])
                for item in entries:
                    uid = str(item.get("value") or "") if isinstance(item, dict) else ""
                    if uid not in self._users or self._users[uid].org_id != org_id:
                        raise ScimError(400, f"unknown member id {uid!r}", "invalidValue")
                    grp.members.add(uid)
                    touched_users.add(uid)
            elif root == "members" and kind == "remove":
                if "[" in path and "]" in path:
                    # Okta shape: members[value eq "usr_..."]
                    match = re.search(r'value\s+eq\s+"([^"]+)"', path, flags=re.IGNORECASE)
                    if not match:
                        raise ScimError(400, f"invalid member filter {path!r}", "invalidFilter")
                    uid = match.group(1)
                    grp.members.discard(uid)
                    touched_users.add(uid)
                elif isinstance(value, list):
                    # Entra shape: {"op": "Remove", "path": "members", "value": [{"value": "usr_..."}]}
                    for item in value:
                        if isinstance(item, dict) and item.get("value"):
                            uid = str(item["value"])
                            grp.members.discard(uid)
                            touched_users.add(uid)
                else:
                    touched_users.update(grp.members)
                    grp.members.clear()
            elif root == "members" and kind == "replace":
                touched_users.update(grp.members)
                new_members: set[str] = set()
                for item in value or []:
                    if isinstance(item, dict) and item.get("value"):
                        uid = str(item["value"])
                        if uid not in self._users or self._users[uid].org_id != org_id:
                            raise ScimError(400, f"unknown member id {uid!r}", "invalidValue")
                        new_members.add(uid)
                        touched_users.add(uid)
                grp.members = new_members
            elif kind == "replace" and root == "displayname" and value:
                grp.display_name = str(value).strip()
            else:
                raise ScimError(400, f"unsupported group patch {kind} {path}", "invalidSyntax")

        for uid in touched_users:
            self._recompute_role_bindings(uid)
        self._audit(
            "scim.group.patched",
            target_id=grp.id,
            details={"displayName": grp.display_name, "member_count": len(grp.members)},
        )
        return self._group_resource(grp)


# -------------------------------------------------------------------------------------------------
# Structured Rehearsal Report & Turnkey Rehearsal Engines
# -------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class RehearsalStepResult:
    name: str
    passed: bool
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "details": dict(self.details)}


@dataclass(frozen=True)
class IamRehearsalReport:
    provider: Literal["okta", "entra"]
    org_id: str
    issuer: str
    tenant_id: Optional[str]
    passed: bool
    steps: tuple[RehearsalStepResult, ...]
    role_mapping_verified: dict[str, str]
    deprovision_verified: bool
    audit_events: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "org_id": self.org_id,
            "issuer": self.issuer,
            "tenant_id": self.tenant_id,
            "passed": self.passed,
            "steps": [s.to_dict() for s in self.steps],
            "role_mapping_verified": dict(self.role_mapping_verified),
            "deprovision_verified": self.deprovision_verified,
            "audit_events": list(self.audit_events),
        }


def rehearse_okta_oidc_scim(
    *,
    org_id: str = "org_rehearsal_okta",
    issuer: str = "https://acme.okta.com/oauth2/default",
    client_id: str = "boss-okta-enterprise",
    actor: str = "iam-rehearsal",
) -> IamRehearsalReport:
    """Run deterministic end-to-end Okta OIDC + SCIM 2.0 rehearsal."""
    now = int(time.time())
    nonce = "okta-rehearsal-nonce-9f8e7d6c"
    fixture = OidcProviderFixture.create(
        provider="okta", issuer=issuer, client_id=client_id
    )
    steps: list[RehearsalStepResult] = []

    # 1. OIDC discovery + strict Okta issuer checks (incl. negative check on -admin host)
    doc = validate_oidc_discovery(
        fixture.discovery_document, provider="okta", expected_issuer=fixture.issuer
    )
    admin_issuer_refused = False
    try:
        okta_issuer("https://acme-admin.okta.com")
    except ValueError:
        admin_issuer_refused = True
    steps.append(
        RehearsalStepResult(
            name="oidc_discovery",
            passed=bool(doc["jwks_uri"].startswith("https://") and admin_issuer_refused),
            details={"issuer": doc["issuer"], "admin_host_refused": admin_issuer_refused},
        )
    )

    # 2. ID token verification + claim extraction + negative nonce/aud/iss/alg checks
    token = fixture.sign_id_token(
        {
            "iss": fixture.issuer,
            "sub": "00u1okta2subject3",
            "aud": client_id,
            "nonce": nonce,
            "iat": now - 5,
            "nbf": now - 5,
            "exp": now + 300,
            "email": "alice.operator@acme.example",
            "name": "Alice Operator",
            "groups": ["BOSS-Viewers", "All-Employees"],
        }
    )
    verified = verify_oidc_id_token(
        token,
        provider="okta",
        expected_issuer=fixture.issuer,
        client_id=client_id,
        expected_nonce=nonce,
        jwks=fixture.jwks,
        now=now,
    )
    bad_nonce_refused = False
    try:
        verify_oidc_id_token(
            token,
            provider="okta",
            expected_issuer=fixture.issuer,
            client_id=client_id,
            expected_nonce="wrong-nonce",
            jwks=fixture.jwks,
            now=now,
        )
    except SsoError as exc:
        bad_nonce_refused = exc.code == "nonce_mismatch"

    bad_aud_refused = False
    try:
        verify_oidc_id_token(
            token,
            provider="okta",
            expected_issuer=fixture.issuer,
            client_id="wrong-client",
            expected_nonce=nonce,
            jwks=fixture.jwks,
            now=now,
        )
    except SsoError as exc:
        bad_aud_refused = exc.code == "audience_mismatch"

    bad_iss_refused = False
    try:
        verify_oidc_id_token(
            token,
            provider="okta",
            expected_issuer="https://other.okta.com/oauth2/default",
            client_id=client_id,
            expected_nonce=nonce,
            jwks=fixture.jwks,
            now=now,
        )
    except SsoError as exc:
        bad_iss_refused = exc.code == "issuer_mismatch"

    steps.append(
        RehearsalStepResult(
            name="oidc_id_token_validation",
            passed=(
                verified.subject == "00u1okta2subject3"
                and verified.email == "alice.operator@acme.example"
                and verified.resolved_roles == ("viewer",)
                and verified.unmapped_groups == ("All-Employees",)
                and bad_nonce_refused
                and bad_aud_refused
                and bad_iss_refused
            ),
            details={
                "identity": verified.to_dict(),
                "bad_nonce_refused": bad_nonce_refused,
                "bad_aud_refused": bad_aud_refused,
                "bad_iss_refused": bad_iss_refused,
            },
        )
    )

    # 3. SCIM 2.0 POST /Users + PUT/PATCH /Users/{id} + forbidden roles refusal
    directory = ScimRehearsalDirectory(org_id=org_id, provider="okta")
    created_user = directory.post_user(
        org_id,
        {
            "schemas": [USER_SCHEMA],
            "externalId": verified.subject,
            "userName": verified.email,
            "displayName": "Alice Operator",
            "emails": [{"value": verified.email, "primary": True, "type": "work"}],
            "active": True,
        },
    )
    user_id = created_user["id"]

    role_injection_refused = False
    try:
        directory.post_user(
            org_id,
            {
                "schemas": [USER_SCHEMA],
                "userName": "evil@acme.example",
                "roles": [{"value": "owner"}],
            },
        )
    except ScimError as exc:
        role_injection_refused = exc.status == 400

    updated_user = directory.put_user(
        org_id,
        user_id,
        {
            "schemas": [USER_SCHEMA],
            "userName": verified.email,
            "displayName": "Alice Ops Lead",
            "active": True,
        },
    )
    patched_user = directory.patch_user(
        org_id,
        user_id,
        {
            "schemas": [PATCH_SCHEMA],
            "Operations": [{"op": "replace", "value": {"displayName": "Alice SRE"}}],
        },
    )
    steps.append(
        RehearsalStepResult(
            name="scim_user_lifecycle",
            passed=(
                updated_user["displayName"] == "Alice Ops Lead"
                and patched_user["displayName"] == "Alice SRE"
                and role_injection_refused
            ),
            details={
                "user_id": user_id,
                "role_injection_refused": role_injection_refused,
            },
        )
    )

    # 4. SCIM 2.0 POST /Groups + PATCH /Groups/{id} + role upgrade/downgrade + unmapped fail-closed
    group_ids: dict[str, str] = {}
    for group_name in CANONICAL_GROUP_ROLE_MAP:
        grp = directory.post_group(
            org_id,
            {"schemas": [GROUP_SCHEMA], "displayName": group_name, "externalId": f"okta-{group_name}"},
        )
        group_ids[group_name] = grp["id"]
    unmapped_grp = directory.post_group(
        org_id,
        {"schemas": [GROUP_SCHEMA], "displayName": "Shadow-SuperAdmins", "externalId": "okta-shadow"},
    )

    # Add to BOSS-Viewers -> viewer
    directory.patch_group(
        org_id,
        group_ids["BOSS-Viewers"],
        {
            "schemas": [PATCH_SCHEMA],
            "Operations": [{"op": "add", "path": "members", "value": [{"value": user_id}]}],
        },
    )
    roles_viewer = directory.effective_roles(org_id, user_id)

    # Upgrade: add to BOSS-Operators -> (operator, viewer)
    directory.patch_group(
        org_id,
        group_ids["BOSS-Operators"],
        {
            "schemas": [PATCH_SCHEMA],
            "Operations": [{"op": "add", "path": "members", "value": [{"value": user_id}]}],
        },
    )
    roles_upgraded = directory.effective_roles(org_id, user_id)

    # Unmapped group: add to Shadow-SuperAdmins -> zero privilege escalation
    directory.patch_group(
        org_id,
        unmapped_grp["id"],
        {
            "schemas": [PATCH_SCHEMA],
            "Operations": [{"op": "add", "path": "members", "value": [{"value": user_id}]}],
        },
    )
    roles_after_unmapped = directory.effective_roles(org_id, user_id)

    # Downgrade: Okta-style remove from BOSS-Operators -> (viewer,)
    directory.patch_group(
        org_id,
        group_ids["BOSS-Operators"],
        {
            "schemas": [PATCH_SCHEMA],
            "Operations": [{"op": "remove", "path": f'members[value eq "{user_id}"]'}],
        },
    )
    roles_downgraded = directory.effective_roles(org_id, user_id)

    # Verify all 5 canonical groups map cleanly
    all_five_ok = True
    for gname, expected_role in CANONICAL_GROUP_ROLE_MAP.items():
        mapped, _ = resolve_boss_roles([gname])
        if mapped != (expected_role,):
            all_five_ok = False

    steps.append(
        RehearsalStepResult(
            name="scim_group_role_mapping",
            passed=(
                roles_viewer == ("viewer",)
                and roles_upgraded == ("operator", "viewer")
                and roles_after_unmapped == ("operator", "viewer")
                and roles_downgraded == ("viewer",)
                and all_five_ok
            ),
            details={
                "roles_viewer": list(roles_viewer),
                "roles_upgraded": list(roles_upgraded),
                "roles_after_unmapped": list(roles_after_unmapped),
                "roles_downgraded": list(roles_downgraded),
                "all_five_canonical_mapped": all_five_ok,
            },
        )
    )

    # 5. Tenant confinement negative test
    cross_org_refused = False
    try:
        directory.effective_roles("org_other_tenant", user_id)
    except TenantConfinementError:
        cross_org_refused = True
    steps.append(
        RehearsalStepResult(
            name="tenant_confinement",
            passed=cross_org_refused,
            details={"cross_org_refused": cross_org_refused},
        )
    )

    # 6. Active session + SCIM deprovisioning (active: false) immediately revokes roles & sessions
    directory.create_session(
        org_id, user_id, issuer=fixture.issuer, subject=verified.subject
    )
    sessions_before = len(directory.active_sessions(org_id, user_id))
    deprovisioned = directory.patch_user(
        org_id,
        user_id,
        {
            "schemas": [PATCH_SCHEMA],
            "Operations": [{"op": "replace", "value": {"active": False}}],
        },
    )
    sessions_after = len(directory.active_sessions(org_id, user_id))
    roles_after_deprov = directory.effective_roles(org_id, user_id)
    deprov_ok = (
        sessions_before == 1
        and sessions_after == 0
        and deprovisioned["active"] is False
        and roles_after_deprov == ()
    )
    steps.append(
        RehearsalStepResult(
            name="scim_deprovisioning_revocation",
            passed=deprov_ok,
            details={
                "sessions_before": sessions_before,
                "sessions_after": sessions_after,
                "active_after": deprovisioned["active"],
                "effective_roles_after": list(roles_after_deprov),
                "actor": actor,
            },
        )
    )

    return IamRehearsalReport(
        provider="okta",
        org_id=org_id,
        issuer=fixture.issuer,
        tenant_id=None,
        passed=all(s.passed for s in steps),
        steps=tuple(steps),
        role_mapping_verified=dict(CANONICAL_GROUP_ROLE_MAP),
        deprovision_verified=deprov_ok,
        audit_events=tuple(directory.audit_events),
    )


def rehearse_entra_oidc_scim(
    *,
    org_id: str = "org_rehearsal_entra",
    tenant_id: str = "11111111-2222-3333-4444-555555555555",
    client_id: str = "boss-entra-enterprise",
    group_guid_map: Optional[Mapping[str, str]] = None,
    actor: str = "iam-rehearsal",
) -> IamRehearsalReport:
    """Run deterministic end-to-end Microsoft Entra ID OIDC + SCIM 2.0 rehearsal."""
    now = int(time.time())
    nonce = "entra-rehearsal-nonce-4a3b2c1d"
    guid_map = dict(DEFAULT_ENTRA_GROUP_GUID_MAP if group_guid_map is None else group_guid_map)
    reverse_guid = {name: gid for gid, name in guid_map.items()}
    pinned_issuer = entra_issuer(tenant_id)
    fixture = OidcProviderFixture.create(
        provider="entra",
        issuer=pinned_issuer,
        client_id=client_id,
        tenant_id=tenant_id,
    )
    steps: list[RehearsalStepResult] = []

    # 1. OIDC discovery & strict tenant issuer enforcement (refuses 'common' & wrong tenant)
    doc = validate_oidc_discovery(
        fixture.discovery_document,
        provider="entra",
        expected_issuer=pinned_issuer,
        expected_tenant_id=tenant_id,
    )
    common_refused = False
    try:
        entra_issuer("common")
    except ValueError:
        common_refused = True
    steps.append(
        RehearsalStepResult(
            name="oidc_discovery_tenant_pinning",
            passed=bool(doc["issuer"] == pinned_issuer and common_refused),
            details={
                "issuer": doc["issuer"],
                "tenant_id": tenant_id.lower(),
                "common_tenant_refused": common_refused,
            },
        )
    )

    # 2. Entra ID token verification (oid/sub, preferred_username, tid, GUID groups)
    viewer_guid = reverse_guid.get("BOSS-Viewers", "00000000-0000-4000-8000-000000000005")
    unknown_guid = "99999999-9999-4999-8999-999999999999"
    token = fixture.sign_id_token(
        {
            "iss": pinned_issuer,
            "sub": "entra-pairwise-sub-001",
            "oid": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            "tid": tenant_id.lower(),
            "aud": client_id,
            "nonce": nonce,
            "iat": now - 5,
            "nbf": now - 5,
            "exp": now + 300,
            "preferred_username": "bob.auditor@contoso.example",
            "name": "Bob Auditor",
            "groups": [viewer_guid, unknown_guid],
        }
    )
    verified = verify_oidc_id_token(
        token,
        provider="entra",
        expected_issuer=pinned_issuer,
        client_id=client_id,
        expected_nonce=nonce,
        jwks=fixture.jwks,
        expected_tenant_id=tenant_id,
        group_guid_map=guid_map,
        now=now,
    )

    # Negative check: cross-tenant tid must be refused fail-closed
    cross_tenant_token = fixture.sign_id_token(
        {
            "iss": pinned_issuer,
            "sub": "entra-cross-sub",
            "oid": "ffffffff-0000-4000-8000-111111111111",
            "tid": "22222222-3333-4444-5555-666666666666",
            "aud": client_id,
            "nonce": nonce,
            "iat": now - 5,
            "exp": now + 300,
            "preferred_username": "mallory@other.example",
            "groups": [viewer_guid],
        }
    )
    cross_tenant_refused = False
    try:
        verify_oidc_id_token(
            cross_tenant_token,
            provider="entra",
            expected_issuer=pinned_issuer,
            client_id=client_id,
            expected_nonce=nonce,
            jwks=fixture.jwks,
            expected_tenant_id=tenant_id,
            group_guid_map=guid_map,
            now=now,
        )
    except SsoError as exc:
        cross_tenant_refused = exc.code == "entra_tenant_mismatch"

    steps.append(
        RehearsalStepResult(
            name="oidc_entra_id_token_validation",
            passed=(
                verified.oid == "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
                and verified.email == "bob.auditor@contoso.example"
                and verified.tenant_id == tenant_id.lower()
                and verified.resolved_roles == ("viewer",)
                and verified.unmapped_groups == (unknown_guid,)
                and cross_tenant_refused
            ),
            details={
                "identity": verified.to_dict(),
                "cross_tenant_tid_refused": cross_tenant_refused,
            },
        )
    )

    # 3. SCIM 2.0 POST /Users + PATCH /Users/{id} (Entra capitalized op/path shape)
    directory = ScimRehearsalDirectory(
        org_id=org_id, provider="entra", group_guid_map=guid_map
    )
    created_user = directory.post_user(
        org_id,
        {
            "schemas": [USER_SCHEMA],
            "externalId": verified.oid,
            "userName": verified.email,
            "displayName": "Bob Auditor",
            "emails": [{"value": verified.email, "primary": True, "type": "work"}],
            "active": True,
        },
    )
    user_id = created_user["id"]
    patched_user = directory.patch_user(
        org_id,
        user_id,
        {
            "schemas": [PATCH_SCHEMA],
            "Operations": [
                {"op": "Replace", "path": "displayName", "value": "Bob Compliance Auditor"}
            ],
        },
    )
    steps.append(
        RehearsalStepResult(
            name="scim_entra_user_lifecycle",
            passed=(
                created_user["externalId"] == verified.oid
                and patched_user["displayName"] == "Bob Compliance Auditor"
            ),
            details={"user_id": user_id, "externalId": created_user["externalId"]},
        )
    )

    # 4. SCIM 2.0 POST /Groups (with Entra GUID externalId) + PATCH /Groups/{id}
    group_ids: dict[str, str] = {}
    for gguid, gname in guid_map.items():
        grp = directory.post_group(
            org_id,
            {"schemas": [GROUP_SCHEMA], "displayName": gname, "externalId": gguid},
        )
        group_ids[gname] = grp["id"]
    unmapped_grp = directory.post_group(
        org_id,
        {
            "schemas": [GROUP_SCHEMA],
            "displayName": "Entra-Unmapped-Directory-Group",
            "externalId": unknown_guid,
        },
    )

    # Add to BOSS-Viewers -> viewer
    directory.patch_group(
        org_id,
        group_ids["BOSS-Viewers"],
        {
            "schemas": [PATCH_SCHEMA],
            "Operations": [{"op": "Add", "path": "members", "value": [{"value": user_id}]}],
        },
    )
    roles_viewer = directory.effective_roles(org_id, user_id)

    # Add to BOSS-Auditors -> (viewer, auditor)
    directory.patch_group(
        org_id,
        group_ids["BOSS-Auditors"],
        {
            "schemas": [PATCH_SCHEMA],
            "Operations": [{"op": "Add", "path": "members", "value": [{"value": user_id}]}],
        },
    )
    roles_auditor = directory.effective_roles(org_id, user_id)

    # Add to unmapped Entra GUID group -> zero escalation
    directory.patch_group(
        org_id,
        unmapped_grp["id"],
        {
            "schemas": [PATCH_SCHEMA],
            "Operations": [{"op": "Add", "path": "members", "value": [{"value": user_id}]}],
        },
    )
    roles_after_unmapped = directory.effective_roles(org_id, user_id)

    # Entra-style Remove member from BOSS-Viewers -> (auditor,)
    directory.patch_group(
        org_id,
        group_ids["BOSS-Viewers"],
        {
            "schemas": [PATCH_SCHEMA],
            "Operations": [{"op": "Remove", "path": "members", "value": [{"value": user_id}]}],
        },
    )
    roles_after_remove = directory.effective_roles(org_id, user_id)

    # Verify all 5 Entra GUIDs map to canonical BOSS roles
    all_five_guid_ok = all(
        resolve_boss_roles([gguid], group_guid_map=guid_map)[0]
        == (CANONICAL_GROUP_ROLE_MAP[gname],)
        for gguid, gname in guid_map.items()
        if gname in CANONICAL_GROUP_ROLE_MAP
    )

    steps.append(
        RehearsalStepResult(
            name="scim_entra_guid_group_mapping",
            passed=(
                roles_viewer == ("viewer",)
                and roles_auditor == ("viewer", "auditor")
                and roles_after_unmapped == ("viewer", "auditor")
                and roles_after_remove == ("auditor",)
                and all_five_guid_ok
            ),
            details={
                "roles_viewer": list(roles_viewer),
                "roles_auditor": list(roles_auditor),
                "roles_after_unmapped": list(roles_after_unmapped),
                "roles_after_remove": list(roles_after_remove),
                "all_five_guid_mapped": all_five_guid_ok,
            },
        )
    )

    # 5. Tenant confinement negative check
    cross_org_refused = False
    try:
        directory.patch_user(
            "org_wrong_tenant",
            user_id,
            {"schemas": [PATCH_SCHEMA], "Operations": [{"op": "Replace", "path": "active", "value": False}]},
        )
    except TenantConfinementError:
        cross_org_refused = True
    steps.append(
        RehearsalStepResult(
            name="tenant_confinement",
            passed=cross_org_refused,
            details={"cross_org_refused": cross_org_refused},
        )
    )

    # 6. Active session + Entra SCIM deprovisioning (active: false) revokes roles & sessions immediately
    directory.create_session(
        org_id, user_id, issuer=pinned_issuer, subject=verified.subject
    )
    sessions_before = len(directory.active_sessions(org_id, user_id))
    deprovisioned = directory.patch_user(
        org_id,
        user_id,
        {
            "schemas": [PATCH_SCHEMA],
            "Operations": [{"op": "Replace", "path": "active", "value": False}],
        },
    )
    sessions_after = len(directory.active_sessions(org_id, user_id))
    roles_after_deprov = directory.effective_roles(org_id, user_id)
    deprov_ok = (
        sessions_before == 1
        and sessions_after == 0
        and deprovisioned["active"] is False
        and roles_after_deprov == ()
    )
    steps.append(
        RehearsalStepResult(
            name="scim_entra_deprovisioning_revocation",
            passed=deprov_ok,
            details={
                "sessions_before": sessions_before,
                "sessions_after": sessions_after,
                "active_after": deprovisioned["active"],
                "effective_roles_after": list(roles_after_deprov),
                "actor": actor,
            },
        )
    )

    return IamRehearsalReport(
        provider="entra",
        org_id=org_id,
        issuer=pinned_issuer,
        tenant_id=tenant_id.lower(),
        passed=all(s.passed for s in steps),
        steps=tuple(steps),
        role_mapping_verified=dict(CANONICAL_GROUP_ROLE_MAP),
        deprovision_verified=deprov_ok,
        audit_events=tuple(directory.audit_events),
    )


__all__ = [
    "CANONICAL_GROUP_ROLE_MAP",
    "DEFAULT_ENTRA_GROUP_GUID_MAP",
    "IamRehearsalReport",
    "OidcProviderFixture",
    "RehearsalGroup",
    "RehearsalSession",
    "RehearsalStepResult",
    "RehearsalUser",
    "ScimRehearsalDirectory",
    "TenantConfinementError",
    "VerifiedOidcIdentity",
    "entra_issuer",
    "rehearse_entra_oidc_scim",
    "rehearse_okta_oidc_scim",
    "resolve_boss_roles",
    "validate_oidc_discovery",
    "verify_oidc_id_token",
]
