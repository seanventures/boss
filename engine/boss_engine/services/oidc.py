from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Optional
from urllib.error import URLError

import jwt
from jwt import PyJWKClient
from jwt.exceptions import PyJWTError

from ..config import Settings

# Explicit JWKS HTTP timeout. PyJWKClient defaults to 30s if omitted; a slow or
# wedged IdP must not hang an authenticated request open. Fail closed below.
JWKS_HTTP_TIMEOUT_SECONDS = 5.0

_JWKS_TRANSPORT_ERRORS = (TimeoutError, URLError, OSError, ConnectionError)

# The only algorithms a bearer token is ever verified with: asymmetric signatures checked against
# the IdP's published public keys. BOSS_OIDC_ALLOWED_ALGORITHMS can narrow this, never widen it:
# "none" and the HMAC family (HS256/384/512) are dropped from whatever is configured, so a token
# signed with the IdP's PUBLIC key as an HMAC secret (alg confusion) can never verify.
ASYMMETRIC_ALGORITHMS = frozenset({"RS256", "RS384", "RS512", "PS256", "PS384", "PS512",
                                   "ES256", "ES384", "ES512", "EdDSA"})


class OidcConfigurationError(RuntimeError):
    pass


class OidcAuthenticationError(RuntimeError):
    pass


@dataclass
class OidcPrincipal:
    member_id: str
    subject: str
    issuer: str
    claims: dict[str, Any]


@lru_cache(maxsize=16)
def jwks_client_for_url(
    jwks_url: str, timeout: float = JWKS_HTTP_TIMEOUT_SECONDS
) -> PyJWKClient:
    return PyJWKClient(jwks_url, timeout=timeout)


class OidcAuthenticator:
    def __init__(self, settings: Settings):
        self.settings = settings

    def verify_bearer_token(self, token: str) -> OidcPrincipal:
        if not self.settings.oidc_enabled:
            raise OidcAuthenticationError("OIDC authentication is not enabled.")
        if not self.settings.oidc_configured:
            raise OidcConfigurationError(
                "OIDC authentication is enabled but issuer, audience, JWKS URL, "
                "or allowed algorithms are not configured."
            )
        algorithms = [a for a in self.settings.oidc_algorithm_values if a in ASYMMETRIC_ALGORITHMS]
        if not algorithms:
            raise OidcConfigurationError(
                "BOSS_OIDC_ALLOWED_ALGORITHMS names no asymmetric algorithm "
                f"(allowed: {', '.join(sorted(ASYMMETRIC_ALGORITHMS))}); 'none' and HS* are never used."
            )
        try:
            signing_key = jwks_client_for_url(
                str(self.settings.oidc_jwks_url)
            ).get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=algorithms,
                audience=self.settings.oidc_audience,
                issuer=self.settings.oidc_issuer,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except _JWKS_TRANSPORT_ERRORS as error:
            raise OidcAuthenticationError(
                f"OIDC JWKS fetch failed: {error}"
            ) from error
        except PyJWTError as error:
            raise OidcAuthenticationError(f"Invalid OIDC bearer token: {error}") from error

        member_id = self._principal_from_claims(claims)
        if not member_id:
            raise OidcAuthenticationError(
                "OIDC token did not resolve to a BOSS project member principal."
            )
        return OidcPrincipal(
            member_id=member_id,
            subject=str(claims.get("sub")),
            issuer=str(claims.get("iss")),
            claims=claims,
        )

    def _principal_from_claims(self, claims: dict[str, Any]) -> Optional[str]:
        claim_name = self.settings.oidc_principal_claim.strip()
        if claim_name:
            claim_value = claims.get(claim_name)
            if isinstance(claim_value, str) and claim_value.strip():
                return claim_value.strip()

        subject = claims.get("sub")
        if isinstance(subject, str):
            mapped = self.settings.oidc_subject_principal_map.get(subject)
            if mapped:
                return mapped
        return None
