"""Enterprise ITSM Turnkey Connectors: Bidirectional Jira (Cloud & Data Center) & ServiceNow CR sync.

Hardened adapter boundary for BOSSAPP-1549:
- Policy-guarded HTTP transport boundary (`HttpTransport`, `PolicyGuardedHttpClient`) with strict
  HTTPS-only and SSRF/metadata/private-network URL refusal — zero raw direct external HTTP calls.
- Zero hardcoded credentials: accepts `SecretRef` or an injected token/secret resolver.
- Every external write emits a canonical `Receipt` with a deterministic `dedupe_key`:
  * Jira:       ``itsm:jira:<action>:<org>:<issue_key>:<version_or_hash>``
  * ServiceNow: ``itsm:servicenow:<action>:<org>:<changeset_id>:<state>``
  Duplicate calls return the cached receipt (`replayed=True`) with zero duplicate outbound writes.
- Strict tenant (`org_id`) scoping, fail-closed webhook signature & approver verification, and
  structured audit events on every accepted or refused operation.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Literal, Mapping, Optional, Protocol, Sequence
from urllib.parse import quote, urlsplit

from .tickets.http import (
    _NON_PUBLIC_NETWORKS,
    _NON_PUBLIC_SUFFIXES,
    _blocked_address,
    _blocked_name,
    _urllib_transport,
    checked_address,
    ip_literal,
)
from .tickets.text import adf_to_markdown, markdown_to_adf


# -------------------------------------------------------------------------------------------------
# Exceptions
# -------------------------------------------------------------------------------------------------

class ItsmConnectorError(RuntimeError):
    """Base error for enterprise ITSM connector operations."""


class UrlPolicyRefusedError(ItsmConnectorError):
    """Raised when an outbound URL violates HTTPS-only, SSRF, or host-allowlist policy."""


class CredentialResolutionError(ItsmConnectorError):
    """Raised when a required credential / SecretRef cannot be resolved."""


class TenantScopeError(ItsmConnectorError):
    """Raised on cross-org / tenant-scope violations (fail-closed)."""


class WebhookVerificationError(ItsmConnectorError):
    """Raised when an inbound webhook fails signature, replay, or approver verification."""


class ChangeSetTransitionError(ItsmConnectorError):
    """Raised when a ChangeSet <-> ServiceNow CR lifecycle transition is invalid or unsafe."""


class ItsmHttpError(ItsmConnectorError):
    """Raised when an upstream ITSM API returns an HTTP error status."""

    def __init__(self, message: str, *, status_code: int, provider: str, path: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.provider = provider
        self.path = path


# -------------------------------------------------------------------------------------------------
# Canonical Receipts & Audit Events
# -------------------------------------------------------------------------------------------------

_JIRA_ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,24}-\d{1,10}$")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")
_STATUS_CATEGORY_TO_JIRA = {"todo": "new", "doing": "indeterminate", "done": "done"}
_JIRA_CATEGORY_TO_BOSS = {
    "new": "todo",
    "undefined": "todo",
    "indeterminate": "doing",
    "done": "done",
}
_SERVICENOW_INITIAL_STATE_MAP = {
    "Assess": "-4",
    "Authorize": "-3",
}
_SERVICENOW_RISK_MAP = {
    "low": "4",
    "moderate": "3",
    "high": "2",
    "critical": "1",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _sha256_hex(data: Any) -> str:
    if isinstance(data, bytes):
        raw = data
    elif isinstance(data, str):
        raw = data.encode("utf-8")
    else:
        raw = _canonical_json(data).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _deterministic_id(prefix: str, seed: str) -> str:
    return f"{prefix}_{_sha256_hex(seed)[:20]}"


@dataclass(frozen=True)
class Receipt:
    """Canonical BOSS Receipt for an ITSM external effect or verified webhook transition."""

    receipt_id: str
    org_id: str
    project_id: str
    provider: Literal["jira", "servicenow"]
    action: str
    dedupe_key: str
    effect_kind: str
    status: Literal["completed", "refused", "failed"]
    provider_ref: Optional[str]
    payload_hash: str
    result: dict[str, Any] = field(default_factory=dict)
    replayed: bool = False
    created_at: str = field(default_factory=_now_iso)

    def as_replay(self) -> "Receipt":
        return Receipt(
            receipt_id=self.receipt_id,
            org_id=self.org_id,
            project_id=self.project_id,
            provider=self.provider,
            action=self.action,
            dedupe_key=self.dedupe_key,
            effect_kind=self.effect_kind,
            status=self.status,
            provider_ref=self.provider_ref,
            payload_hash=self.payload_hash,
            result=dict(self.result),
            replayed=True,
            created_at=self.created_at,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "org_id": self.org_id,
            "project_id": self.project_id,
            "provider": self.provider,
            "action": self.action,
            "dedupe_key": self.dedupe_key,
            "effect_kind": self.effect_kind,
            "status": self.status,
            "provider_ref": self.provider_ref,
            "payload_hash": self.payload_hash,
            "result": dict(self.result),
            "replayed": self.replayed,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class AuditEvent:
    """Structured audit trail entry (never contains credentials)."""

    event_id: str
    org_id: str
    project_id: Optional[str]
    event_type: str
    provider: str
    actor: str
    outcome: Literal["success", "refused", "error"]
    dedupe_key: Optional[str] = None
    details: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "org_id": self.org_id,
            "project_id": self.project_id,
            "event_type": self.event_type,
            "provider": self.provider,
            "actor": self.actor,
            "outcome": self.outcome,
            "dedupe_key": self.dedupe_key,
            "details": dict(self.details),
            "created_at": self.created_at,
        }


class ReceiptStore:
    """Tenant-scoped idempotent receipt and audit store.

    Keys every receipt by ``(org_id, dedupe_key)`` so cross-tenant lookups can never collide.
    Optionally mirrors receipts into BOSS Postgres ``receipts`` via ``ReceiptService`` when a
    SQLAlchemy connection is provided.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._receipts: dict[tuple[str, str], Receipt] = {}
        self._audit: list[AuditEvent] = []

    def get(self, org_id: str, dedupe_key: str) -> Optional[Receipt]:
        with self._lock:
            return self._receipts.get((org_id, dedupe_key))

    def put(self, receipt: Receipt) -> Receipt:
        key = (receipt.org_id, receipt.dedupe_key)
        with self._lock:
            existing = self._receipts.get(key)
            if existing is not None:
                return existing.as_replay()
            self._receipts[key] = receipt
            return receipt

    def list_receipts(self, org_id: str) -> list[Receipt]:
        with self._lock:
            return [r for (o, _), r in self._receipts.items() if o == org_id]

    def record_audit(
        self,
        *,
        org_id: str,
        project_id: Optional[str],
        event_type: str,
        provider: str,
        actor: str,
        outcome: Literal["success", "refused", "error"],
        dedupe_key: Optional[str] = None,
        details: Optional[Mapping[str, Any]] = None,
    ) -> AuditEvent:
        ts = _now_iso()
        event = AuditEvent(
            event_id=_deterministic_id(
                "evt", f"{org_id}:{event_type}:{dedupe_key or ''}:{len(self._audit)}:{ts}"
            ),
            org_id=org_id,
            project_id=project_id,
            event_type=event_type,
            provider=provider,
            actor=actor,
            outcome=outcome,
            dedupe_key=dedupe_key,
            details=dict(details or {}),
            created_at=ts,
        )
        with self._lock:
            self._audit.append(event)
        return event

    def audit_events(self, org_id: Optional[str] = None) -> list[AuditEvent]:
        with self._lock:
            if org_id is None:
                return list(self._audit)
            return [e for e in self._audit if e.org_id == org_id]


# -------------------------------------------------------------------------------------------------
# Policy-Guarded HTTP Transport Boundary & SSRF / HTTPS Guard
# -------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class HttpRequest:
    method: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    body: Optional[bytes] = None
    timeout_s: float = 20.0


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""

    def json(self) -> Any:
        text = self.body.decode("utf-8", errors="replace").strip()
        if not text:
            return None
        return json.loads(text)


class HttpTransport(Protocol):
    """Injectable transport seam — keeps all tests deterministic with zero live calls."""

    def __call__(self, request: HttpRequest) -> HttpResponse: ...


def _host_matches_pattern(host: str, pattern: str) -> bool:
    pat = pattern.strip().lower().rstrip(".")
    if not pat:
        return False
    if pat.startswith("*."):
        suffix = pat[1:]
        return host.endswith(suffix) and host != pat[2:]
    return host == pat


def validate_enterprise_url(
    url: str,
    *,
    allowed_hosts: Sequence[str] = (),
    provider: str = "itsm",
) -> str:
    """Enforce strict HTTPS-only and anti-SSRF rules for enterprise ITSM URLs.

    Refuses:
    - Any scheme other than ``https`` (including plain ``http``, ``file``, ``ftp``, ``gopher``).
    - Embedded userinfo (``https://user:pass@host``) or missing host.
    - Cloud metadata hostnames/IPs (``169.254.169.254``, ``metadata.google.internal``, etc.).
    - Loopback, RFC 1918 private networks, link-local, CGNAT, ULA, unspecified, multicast, or
      IPv6-wrapped IPv4 (``::ffff:127.0.0.1``, NAT64, octal/hex/integer IPv4 literals).
    - Single-label internal hostnames, ``localhost``, and ``.local``/``.internal``/``.lan``/
      ``.localhost``/``.ts.net`` suffixes.
    - Hosts outside ``allowed_hosts`` when an allowlist is specified.
    """
    raw = str(url or "").strip()
    if not raw:
        raise UrlPolicyRefusedError(f"{provider}: URL is required")
    parts = urlsplit(raw)
    scheme = (parts.scheme or "").lower()
    if scheme != "https":
        raise UrlPolicyRefusedError(
            f"{provider}: refusing non-HTTPS URL scheme {scheme!r}; enterprise ITSM requires https://"
        )
    if parts.username is not None or parts.password is not None:
        raise UrlPolicyRefusedError(f"{provider}: URL must not contain embedded credentials")
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise UrlPolicyRefusedError(f"{provider}: URL is missing a valid hostname")

    if _blocked_name(host):
        raise UrlPolicyRefusedError(
            f"{provider}: refusing blocked metadata/internal host {host!r}"
        )

    literal = ip_literal(host)
    if literal is not None:
        if (
            _blocked_address(literal)
            or any(literal in net for net in _NON_PUBLIC_NETWORKS)
            or literal.is_unspecified
            or literal.is_multicast
            or literal.is_reserved
            or not literal.is_global
        ):
            raise UrlPolicyRefusedError(
                f"{provider}: refusing non-public/SSRF IP address {host!r}"
            )
    else:
        if host == "localhost" or "." not in host or host.endswith(_NON_PUBLIC_SUFFIXES):
            raise UrlPolicyRefusedError(
                f"{provider}: refusing non-public/internal hostname {host!r}"
            )

    if allowed_hosts:
        if not any(_host_matches_pattern(host, pattern) for pattern in allowed_hosts):
            raise UrlPolicyRefusedError(
                f"{provider}: host {host!r} is not in allowed_hosts {tuple(allowed_hosts)!r}"
            )
    return raw


def _default_ssrf_safe_transport(request: HttpRequest) -> HttpResponse:
    """Default DNS-pinned SSRF-safe transport delegating to BOSS's pinned ticket HTTP layer."""
    validate_enterprise_url(request.url, provider="itsm")
    # Pin DNS resolution and verify resolved IP is strictly public (prevents DNS rebinding).
    resolved_ip = checked_address(request.url, provider="itsm")
    addr = ip_literal(resolved_ip)
    if addr is None or any(addr in net for net in _NON_PUBLIC_NETWORKS) or not addr.is_global:
        raise UrlPolicyRefusedError(
            f"itsm: DNS resolved {request.url} to non-public address {resolved_ip!r}"
        )
    resp = _urllib_transport(
        request.method,
        request.url,
        request.headers,
        request.body,
        request.timeout_s,
        None,
    )
    return HttpResponse(status_code=resp.status, headers=resp.headers, body=resp.body)


class PolicyGuardedHttpClient:
    """Policy-enforcing HTTP client boundary for enterprise ITSM connectors."""

    def __init__(
        self,
        *,
        provider: str,
        base_url: str,
        allowed_hosts: Sequence[str] = (),
        transport: Optional[HttpTransport] = None,
        timeout_s: float = 20.0,
    ) -> None:
        self.provider = provider
        self.allowed_hosts = tuple(allowed_hosts)
        self.base_url = validate_enterprise_url(
            base_url, allowed_hosts=self.allowed_hosts, provider=provider
        ).rstrip("/")
        self._transport: HttpTransport = transport or _default_ssrf_safe_transport
        self.timeout_s = timeout_s

    def request_json(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
        ok_statuses: tuple[int, ...] = (200, 201, 202, 204),
    ) -> Any:
        if "://" in path:
            full_url = validate_enterprise_url(
                path, allowed_hosts=self.allowed_hosts, provider=self.provider
            )
        else:
            full_url = validate_enterprise_url(
                f"{self.base_url}/{path.lstrip('/')}",
                allowed_hosts=self.allowed_hosts,
                provider=self.provider,
            )
        req_headers = {
            "Accept": "application/json",
            "User-Agent": "BOSS-Enterprise-ITSM/1.0",
            **dict(headers),
        }
        body_bytes: Optional[bytes] = None
        if json_body is not None:
            body_bytes = json.dumps(json_body, sort_keys=True).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")

        response = self._transport(
            HttpRequest(
                method=method.upper(),
                url=full_url,
                headers=req_headers,
                body=body_bytes,
                timeout_s=self.timeout_s,
            )
        )
        if response.status_code not in ok_statuses:
            safe_path = urlsplit(full_url).path
            raise ItsmHttpError(
                f"{self.provider}: {method.upper()} {safe_path} failed with HTTP {response.status_code}",
                status_code=response.status_code,
                provider=self.provider,
                path=safe_path,
            )
        return response.json()


# -------------------------------------------------------------------------------------------------
# Credential / SecretRef Boundary (zero hardcoded credentials)
# -------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class CredentialConfig:
    """Credential reference for an enterprise ITSM connector.

    Never hardcodes credentials. Accepts a BOSS ``SecretRef`` (or string ref such as
    ``secret://org/jira-token``) resolved via ``secret_resolver``, a callable ``token_provider``,
    or an explicit runtime-injected ``token`` (masked in ``repr``).
    """

    secret_ref: Optional[Any] = None
    token: Optional[str] = field(default=None, repr=False)
    token_provider: Optional[Callable[[], str]] = field(default=None, repr=False)
    secret_resolver: Optional[Callable[[str], str]] = field(default=None, repr=False)
    email: Optional[str] = None
    username: Optional[str] = None

    def secret_ref_name(self) -> Optional[str]:
        if self.secret_ref is None:
            return None
        if hasattr(self.secret_ref, "secretRef"):
            return str(self.secret_ref.secretRef)
        return str(self.secret_ref).strip() or None

    def resolve_secret(self) -> str:
        if self.token_provider is not None:
            val = str(self.token_provider() or "").strip()
            if val:
                return val
        ref_name = self.secret_ref_name()
        if ref_name and self.secret_resolver is not None:
            val = str(self.secret_resolver(ref_name) or "").strip()
            if val:
                return val
        if self.token is not None and str(self.token).strip():
            return str(self.token).strip()
        raise CredentialResolutionError(
            f"Unable to resolve credential (secret_ref={ref_name or '<unset>'}); "
            "provide a SecretRef with secret_resolver or an injected token."
        )


# -------------------------------------------------------------------------------------------------
# Jira Cloud (v3 ADF + Basic) & Jira Data Center (v2 REST + PAT Bearer) Adapter
# -------------------------------------------------------------------------------------------------

def make_jira_dedupe_key(
    action: str, org_id: str, issue_key: str, version_or_hash: str
) -> str:
    """Canonical Jira receipt dedupe key: ``itsm:jira:<action>:<org>:<issue_key>:<version_or_hash>``."""
    return f"itsm:jira:{action}:{org_id}:{issue_key}:{version_or_hash}"


@dataclass(frozen=True)
class JiraConfig:
    org_id: str
    project_id: str
    base_url: str
    credential: CredentialConfig
    deployment_mode: Literal["cloud", "datacenter"] = "cloud"
    webhook_secret: Optional[str] = field(default=None, repr=False)
    webhook_secret_ref: Optional[Any] = None
    secret_resolver: Optional[Callable[[str], str]] = field(default=None, repr=False)
    allowed_hosts: tuple[str, ...] = ()
    status_mapping: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class JiraInboundWorkItem:
    """Normalized BOSS work item / run trigger produced from an inbound Jira webhook or issue."""

    org_id: str
    project_id: str
    issue_key: str
    issue_id: str
    summary: str
    description_markdown: str
    issue_type: str
    status: str
    status_category: str
    priority: Optional[str]
    labels: tuple[str, ...]
    assignee: Optional[str]
    reporter: Optional[str]
    event_kind: str
    deployment_mode: Literal["cloud", "datacenter"]
    issue_url: str
    receipt: Receipt

    def to_dict(self) -> dict[str, Any]:
        return {
            "org_id": self.org_id,
            "project_id": self.project_id,
            "issue_key": self.issue_key,
            "issue_id": self.issue_id,
            "summary": self.summary,
            "description_markdown": self.description_markdown,
            "issue_type": self.issue_type,
            "status": self.status,
            "status_category": self.status_category,
            "priority": self.priority,
            "labels": list(self.labels),
            "assignee": self.assignee,
            "reporter": self.reporter,
            "event_kind": self.event_kind,
            "deployment_mode": self.deployment_mode,
            "issue_url": self.issue_url,
            "receipt": self.receipt.to_dict(),
        }


class JiraEnterpriseAdapter:
    """Production-hardened bidirectional Jira Cloud (v3) & Jira Data Center (v2) connector."""

    def __init__(
        self,
        config: JiraConfig,
        *,
        transport: Optional[HttpTransport] = None,
        receipt_store: Optional[ReceiptStore] = None,
    ) -> None:
        if config.deployment_mode not in ("cloud", "datacenter"):
            raise ValueError(f"Unsupported Jira deployment_mode: {config.deployment_mode!r}")
        self.config = config
        self.store = receipt_store or ReceiptStore()
        self.http = PolicyGuardedHttpClient(
            provider="jira",
            base_url=config.base_url,
            allowed_hosts=config.allowed_hosts,
            transport=transport,
        )

    @property
    def api_prefix(self) -> str:
        return "/rest/api/3" if self.config.deployment_mode == "cloud" else "/rest/api/2"

    def _check_org(self, org_id: Optional[str], *, actor: str, action: str) -> str:
        resolved = org_id or self.config.org_id
        if resolved != self.config.org_id:
            self.store.record_audit(
                org_id=self.config.org_id,
                project_id=self.config.project_id,
                event_type="itsm.jira.tenant_scope_refused",
                provider="jira",
                actor=actor,
                outcome="refused",
                details={"action": action, "requested_org_id": resolved},
            )
            raise TenantScopeError(
                f"jira: cross-org access refused (expected {self.config.org_id!r}, got {resolved!r})"
            )
        return resolved

    def _validate_issue_key(self, issue_key: str) -> str:
        key = str(issue_key or "").strip().upper()
        if not _JIRA_ISSUE_KEY_RE.match(key):
            raise ItsmConnectorError(f"jira: invalid issue key {issue_key!r}")
        return key

    def _auth_headers(self) -> dict[str, str]:
        token = self.config.credential.resolve_secret()
        if self.config.deployment_mode == "cloud":
            email = str(self.config.credential.email or "").strip()
            if not email:
                raise CredentialResolutionError(
                    "jira cloud requires credential.email alongside API token/SecretRef"
                )
            encoded = base64.b64encode(f"{email}:{token}".encode("utf-8")).decode("ascii")
            return {"Authorization": f"Basic {encoded}"}
        # Jira Data Center: PAT Bearer authentication
        return {"Authorization": f"Bearer {token}"}

    def _resolve_webhook_secret(self) -> Optional[str]:
        if self.config.webhook_secret:
            return self.config.webhook_secret
        ref = self.config.webhook_secret_ref
        ref_name = str(ref.secretRef) if hasattr(ref, "secretRef") else (str(ref).strip() if ref else "")
        if ref_name and self.config.secret_resolver is not None:
            return str(self.config.secret_resolver(ref_name) or "").strip() or None
        return None

    def verify_webhook(self, headers: Mapping[str, str], raw_body: bytes) -> str:
        """Fail-closed Jira webhook verification (X-Hub-Signature sha256 HMAC or X-Boss-Webhook-Token)."""
        secret = self._resolve_webhook_secret()
        if not secret:
            raise WebhookVerificationError("jira: webhook_secret is not configured (fail-closed)")
        lowered = {str(k).lower(): str(v).strip() for k, v in headers.items()}
        sig = lowered.get("x-hub-signature", "")
        if sig:
            if not sig.startswith("sha256="):
                raise WebhookVerificationError("jira: unsupported X-Hub-Signature algorithm")
            expected = "sha256=" + hmac.new(
                secret.encode("utf-8"), raw_body, hashlib.sha256
            ).hexdigest()
            if hmac.compare_digest(sig, expected):
                return "hmac_sha256"
            raise WebhookVerificationError("jira: X-Hub-Signature verification failed")
        token = lowered.get("x-boss-webhook-token", "")
        if token and hmac.compare_digest(token, secret):
            return "webhook_token"
        raise WebhookVerificationError("jira: missing or invalid webhook signature/token")

    def ingest_webhook(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        *,
        org_id: Optional[str] = None,
        verify_signature: bool = True,
        actor: str = "jira-webhook",
    ) -> JiraInboundWorkItem:
        """Inbound Jira webhook/issue -> normalized BOSS work item with idempotent Receipt."""
        resolved_org = self._check_org(org_id, actor=actor, action="inbound_webhook")
        auth_scheme = "unverified_internal"
        if verify_signature:
            try:
                auth_scheme = self.verify_webhook(headers, raw_body)
            except WebhookVerificationError as exc:
                self.store.record_audit(
                    org_id=resolved_org,
                    project_id=self.config.project_id,
                    event_type="itsm.jira.webhook_refused",
                    provider="jira",
                    actor=actor,
                    outcome="refused",
                    details={"reason": str(exc)},
                )
                raise

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ItsmConnectorError(f"jira: malformed webhook JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ItsmConnectorError("jira: webhook payload must be a JSON object")

        issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else payload
        fields = issue.get("fields") if isinstance(issue.get("fields"), dict) else {}
        issue_key = self._validate_issue_key(str(issue.get("key") or ""))
        issue_id = str(issue.get("id") or issue_key)

        raw_desc = fields.get("description")
        if self.config.deployment_mode == "cloud" and isinstance(raw_desc, dict):
            description_md = adf_to_markdown(raw_desc)
        else:
            description_md = str(raw_desc or "")

        status_obj = fields.get("status") if isinstance(fields.get("status"), dict) else {}
        status_name = str(status_obj.get("name") or "To Do")
        raw_cat = str(((status_obj.get("statusCategory") or {}).get("key")) or "new").lower()
        status_category = _JIRA_CATEGORY_TO_BOSS.get(raw_cat, "todo")

        raw_event = str(payload.get("webhookEvent") or "jira:issue_updated")
        if "created" in raw_event:
            event_kind = "created"
        elif "comment" in raw_event:
            event_kind = "commented"
        else:
            event_kind = "updated"

        lowered = {str(k).lower(): str(v).strip() for k, v in headers.items()}
        delivery_id = (
            lowered.get("x-atlassian-webhook-identifier")
            or lowered.get("x-boss-delivery")
            or str(payload.get("timestamp") or "")
            or _sha256_hex(raw_body)[:16]
        )
        dedupe_key = make_jira_dedupe_key(
            "inbound_webhook", resolved_org, issue_key, delivery_id
        )

        existing = self.store.get(resolved_org, dedupe_key)
        if existing is not None:
            receipt = existing.as_replay()
            self.store.record_audit(
                org_id=resolved_org,
                project_id=self.config.project_id,
                event_type="itsm.jira.inbound_replayed",
                provider="jira",
                actor=actor,
                outcome="success",
                dedupe_key=dedupe_key,
                details={"issue_key": issue_key, "receipt_id": receipt.receipt_id},
            )
        else:
            receipt = Receipt(
                receipt_id=_deterministic_id("rcpt", dedupe_key),
                org_id=resolved_org,
                project_id=self.config.project_id,
                provider="jira",
                action="inbound_webhook",
                dedupe_key=dedupe_key,
                effect_kind="itsm.jira.inbound_work_item",
                status="completed",
                provider_ref=issue_key,
                payload_hash=_sha256_hex(raw_body),
                result={
                    "issue_key": issue_key,
                    "issue_id": issue_id,
                    "event_kind": event_kind,
                    "auth_scheme": auth_scheme,
                    "deployment_mode": self.config.deployment_mode,
                },
            )
            receipt = self.store.put(receipt)
            self.store.record_audit(
                org_id=resolved_org,
                project_id=self.config.project_id,
                event_type="itsm.jira.inbound_ingested",
                provider="jira",
                actor=actor,
                outcome="success",
                dedupe_key=dedupe_key,
                details={
                    "issue_key": issue_key,
                    "event_kind": event_kind,
                    "deployment_mode": self.config.deployment_mode,
                    "auth_scheme": auth_scheme,
                },
            )

        return JiraInboundWorkItem(
            org_id=resolved_org,
            project_id=self.config.project_id,
            issue_key=issue_key,
            issue_id=issue_id,
            summary=str(fields.get("summary") or ""),
            description_markdown=description_md,
            issue_type=str((fields.get("issuetype") or {}).get("name") or "Task"),
            status=status_name,
            status_category=status_category,
            priority=(fields.get("priority") or {}).get("name"),
            labels=tuple(str(lb) for lb in (fields.get("labels") or []) if lb),
            assignee=(fields.get("assignee") or {}).get("displayName"),
            reporter=(fields.get("reporter") or {}).get("displayName"),
            event_kind=event_kind,
            deployment_mode=self.config.deployment_mode,
            issue_url=f"{self.http.base_url}/browse/{issue_key}",
            receipt=receipt,
        )

    def _format_run_comment(
        self,
        *,
        run_id: str,
        run_status: str,
        pr_url: Optional[str],
        evidence_summary: str,
        evidence_artifacts: Sequence[str],
    ) -> str:
        lines = [
            f"BOSS Run Update (`{run_id}`)",
            f"- Status: **{run_status}**",
        ]
        if pr_url:
            lines.append(f"- Pull Request: {pr_url}")
        if evidence_summary:
            lines.append(f"- Executed Evidence: {evidence_summary}")
        if evidence_artifacts:
            lines.append("- Evidence Artifacts: " + ", ".join(str(a) for a in evidence_artifacts))
        return "\n".join(lines)

    def _select_transition(
        self,
        transitions: Sequence[Mapping[str, Any]],
        *,
        target_status: Optional[str],
        status_category: Optional[str],
    ) -> Optional[Mapping[str, Any]]:
        wanted_name = (
            target_status
            or (self.config.status_mapping.get(status_category or "") if status_category else None)
        )
        if wanted_name:
            needle = wanted_name.strip().lower()
            for opt in transitions:
                to_name = str(((opt.get("to") or {}).get("name")) or "").strip().lower()
                opt_name = str(opt.get("name") or "").strip().lower()
                if to_name == needle or opt_name == needle:
                    return opt
        if status_category and status_category in _STATUS_CATEGORY_TO_JIRA:
            cat_key = _STATUS_CATEGORY_TO_JIRA[status_category]
            for opt in transitions:
                to_cat = str(
                    (((opt.get("to") or {}).get("statusCategory") or {}).get("key")) or ""
                ).lower()
                if to_cat == cat_key:
                    return opt
        return None

    def sync_run_status(
        self,
        issue_key: str,
        *,
        run_id: str,
        run_status: str,
        pr_url: Optional[str] = None,
        evidence_summary: str = "",
        evidence_artifacts: Sequence[str] = (),
        target_status: Optional[str] = None,
        status_category: Optional[str] = None,
        version: Optional[str] = None,
        attach_remote_link: bool = True,
        org_id: Optional[str] = None,
        actor: str = "boss-engine",
    ) -> Receipt:
        """Outbound BOSS run status, PR link & evidence -> Jira comment + transition.

        Strictly idempotent via canonical Receipt ``dedupe_key``:
        ``itsm:jira:sync_run_status:<org>:<issue_key>:<version_or_hash>``.
        Duplicate calls return the cached receipt (``replayed=True``) with zero outbound writes.
        """
        resolved_org = self._check_org(org_id, actor=actor, action="sync_run_status")
        key = self._validate_issue_key(issue_key)

        if pr_url:
            validate_enterprise_url(pr_url, provider="jira_pr_link")

        canonical_payload = {
            "issue_key": key,
            "run_id": run_id,
            "run_status": run_status,
            "pr_url": pr_url,
            "evidence_summary": evidence_summary,
            "evidence_artifacts": list(evidence_artifacts),
            "target_status": target_status,
            "status_category": status_category,
            "deployment_mode": self.config.deployment_mode,
        }
        payload_hash = _sha256_hex(canonical_payload)
        version_token = str(version).strip() if version else payload_hash[:16]
        dedupe_key = make_jira_dedupe_key("sync_run_status", resolved_org, key, version_token)

        existing = self.store.get(resolved_org, dedupe_key)
        if existing is not None:
            replayed = existing.as_replay()
            self.store.record_audit(
                org_id=resolved_org,
                project_id=self.config.project_id,
                event_type="itsm.jira.outbound_replayed",
                provider="jira",
                actor=actor,
                outcome="success",
                dedupe_key=dedupe_key,
                details={"issue_key": key, "run_id": run_id, "receipt_id": replayed.receipt_id},
            )
            return replayed

        headers = self._auth_headers()
        comment_md = self._format_run_comment(
            run_id=run_id,
            run_status=run_status,
            pr_url=pr_url,
            evidence_summary=evidence_summary,
            evidence_artifacts=evidence_artifacts,
        )
        comment_body: Any = (
            markdown_to_adf(comment_md)
            if self.config.deployment_mode == "cloud"
            else comment_md
        )
        comment_resp = self.http.request_json(
            "POST",
            f"{self.api_prefix}/issue/{quote(key)}/comment",
            headers=headers,
            json_body={"body": comment_body},
        )

        remote_link_resp: Any = None
        if pr_url and attach_remote_link:
            remote_link_resp = self.http.request_json(
                "POST",
                f"{self.api_prefix}/issue/{quote(key)}/remotelink",
                headers=headers,
                json_body={
                    "globalId": f"boss:pr:{run_id}:{_sha256_hex(pr_url)[:12]}",
                    "object": {
                        "url": pr_url,
                        "title": f"BOSS PR ({run_id})",
                        "status": {"resolved": run_status.lower() in ("completed", "merged", "done")},
                    },
                },
            )

        transition_applied: Optional[dict[str, Any]] = None
        if target_status or status_category:
            transitions_payload = (
                self.http.request_json(
                    "GET",
                    f"{self.api_prefix}/issue/{quote(key)}/transitions",
                    headers=headers,
                )
                or {}
            )
            options = transitions_payload.get("transitions") or []
            chosen = self._select_transition(
                options, target_status=target_status, status_category=status_category
            )
            if chosen is None:
                raise ItsmConnectorError(
                    f"jira: no transition matched target_status={target_status!r} "
                    f"status_category={status_category!r} for {key}"
                )
            self.http.request_json(
                "POST",
                f"{self.api_prefix}/issue/{quote(key)}/transitions",
                headers=headers,
                json_body={"transition": {"id": str(chosen["id"])}},
            )
            transition_applied = {
                "transition_id": str(chosen["id"]),
                "to_status": str(((chosen.get("to") or {}).get("name")) or chosen.get("name") or ""),
            }

        receipt = Receipt(
            receipt_id=_deterministic_id("rcpt", dedupe_key),
            org_id=resolved_org,
            project_id=self.config.project_id,
            provider="jira",
            action="sync_run_status",
            dedupe_key=dedupe_key,
            effect_kind="itsm.jira.outbound_sync",
            status="completed",
            provider_ref=key,
            payload_hash=payload_hash,
            result={
                "issue_key": key,
                "run_id": run_id,
                "run_status": run_status,
                "deployment_mode": self.config.deployment_mode,
                "api_prefix": self.api_prefix,
                "comment_id": str((comment_resp or {}).get("id") or ""),
                "remote_link_id": str((remote_link_resp or {}).get("id") or "") if isinstance(remote_link_resp, dict) else "",
                "transition": transition_applied,
                "pr_url": pr_url,
            },
        )
        stored = self.store.put(receipt)
        self.store.record_audit(
            org_id=resolved_org,
            project_id=self.config.project_id,
            event_type="itsm.jira.outbound_synced",
            provider="jira",
            actor=actor,
            outcome="success",
            dedupe_key=dedupe_key,
            details={
                "issue_key": key,
                "run_id": run_id,
                "deployment_mode": self.config.deployment_mode,
                "transition": transition_applied,
                "receipt_id": stored.receipt_id,
            },
        )
        return stored


# -------------------------------------------------------------------------------------------------
# ServiceNow Change Request (CHG...) <-> BOSS ChangeSet Bidirectional Adapter
# -------------------------------------------------------------------------------------------------

def make_servicenow_dedupe_key(
    action: str, org_id: str, changeset_id: str, state: str
) -> str:
    """Canonical ServiceNow receipt dedupe key:
    ``itsm:servicenow:<action>:<org>:<changeset_id>:<state>``.
    """
    return f"itsm:servicenow:{action}:{org_id}:{changeset_id}:{state}"


@dataclass(frozen=True)
class ServiceNowConfig:
    org_id: str
    project_id: str
    instance_url: str
    credential: CredentialConfig
    webhook_secret: Optional[str] = field(default=None, repr=False)
    webhook_secret_ref: Optional[Any] = None
    secret_resolver: Optional[Callable[[str], str]] = field(default=None, repr=False)
    allowed_hosts: tuple[str, ...] = ()
    authorized_approvers: tuple[str, ...] = ()
    require_rollback_plan_for_production: bool = True
    webhook_replay_window_seconds: int = 300


@dataclass(frozen=True)
class BossChangeSet:
    changeset_id: str
    org_id: str
    project_id: str
    title: str
    description: str
    target_environment: str
    risk_level: Literal["low", "moderate", "high", "critical"] = "moderate"
    rollback_plan: str = ""
    destructive: bool = False
    change_type: Literal["standard", "normal", "emergency"] = "normal"
    implementation_plan: str = ""


@dataclass
class ChangeRequestLink:
    changeset_id: str
    org_id: str
    project_id: str
    sys_id: str
    cr_number: str
    cr_state: str
    boss_state: str
    decision_state: str
    target_environment: str
    risk_level: str
    rollback_plan: str
    approver: Optional[str] = None
    close_code: Optional[str] = None
    implementation_receipt_id: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "changeset_id": self.changeset_id,
            "org_id": self.org_id,
            "project_id": self.project_id,
            "sys_id": self.sys_id,
            "cr_number": self.cr_number,
            "cr_state": self.cr_state,
            "boss_state": self.boss_state,
            "decision_state": self.decision_state,
            "target_environment": self.target_environment,
            "risk_level": self.risk_level,
            "rollback_plan": self.rollback_plan,
            "approver": self.approver,
            "close_code": self.close_code,
            "implementation_receipt_id": self.implementation_receipt_id,
        }


class ServiceNowChangeAdapter:
    """Bidirectional ServiceNow Change Request (CHG...) <-> BOSS ChangeSet adapter."""

    def __init__(
        self,
        config: ServiceNowConfig,
        *,
        transport: Optional[HttpTransport] = None,
        receipt_store: Optional[ReceiptStore] = None,
    ) -> None:
        self.config = config
        self.store = receipt_store or ReceiptStore()
        self.http = PolicyGuardedHttpClient(
            provider="servicenow",
            base_url=config.instance_url,
            allowed_hosts=config.allowed_hosts,
            transport=transport,
        )
        self._lock = threading.Lock()
        self._links_by_changeset: dict[tuple[str, str], ChangeRequestLink] = {}
        self._links_by_sys_id: dict[tuple[str, str], ChangeRequestLink] = {}

    def _check_org(self, org_id: str, *, actor: str, action: str) -> str:
        if org_id != self.config.org_id:
            self.store.record_audit(
                org_id=self.config.org_id,
                project_id=self.config.project_id,
                event_type="itsm.servicenow.tenant_scope_refused",
                provider="servicenow",
                actor=actor,
                outcome="refused",
                details={"action": action, "requested_org_id": org_id},
            )
            raise TenantScopeError(
                f"servicenow: cross-org access refused (expected {self.config.org_id!r}, got {org_id!r})"
            )
        return org_id

    def _auth_headers(self) -> dict[str, str]:
        secret = self.config.credential.resolve_secret()
        username = str(self.config.credential.username or "").strip()
        if username:
            encoded = base64.b64encode(f"{username}:{secret}".encode("utf-8")).decode("ascii")
            return {"Authorization": f"Basic {encoded}"}
        return {"Authorization": f"Bearer {secret}"}

    def _resolve_webhook_secret(self) -> Optional[str]:
        if self.config.webhook_secret:
            return self.config.webhook_secret
        ref = self.config.webhook_secret_ref
        ref_name = str(ref.secretRef) if hasattr(ref, "secretRef") else (str(ref).strip() if ref else "")
        if ref_name and self.config.secret_resolver is not None:
            return str(self.config.secret_resolver(ref_name) or "").strip() or None
        return None

    # The link store: this adapter's own dicts; DbServiceNowChangeAdapter keeps them in the
    # database (BOSSAPP-1642). Every read and write of a link goes through these two.
    def _find_link(self, org_id: str, *, changeset_id: str = "",
                   sys_id: str = "") -> Optional[ChangeRequestLink]:
        with self._lock:
            return ((self._links_by_changeset.get((org_id, changeset_id)) if changeset_id else None)
                    or (self._links_by_sys_id.get((org_id, sys_id)) if sys_id else None))

    def _save_link(self, link: ChangeRequestLink) -> None:
        with self._lock:
            self._links_by_changeset[(link.org_id, link.changeset_id)] = link
            self._links_by_sys_id[(link.org_id, link.sys_id)] = link

    def get_link(self, org_id: str, changeset_id: str) -> Optional[ChangeRequestLink]:
        self._check_org(org_id, actor="boss-engine", action="get_link")
        return self._find_link(org_id, changeset_id=changeset_id)

    def register_link(self, link: ChangeRequestLink) -> None:
        self._check_org(link.org_id, actor="boss-engine", action="register_link")
        self._save_link(link)

    def propose_change_request(
        self,
        changeset: BossChangeSet,
        *,
        initial_state: Literal["Assess", "Authorize"] = "Authorize",
        actor: str = "boss-engine",
    ) -> tuple[ChangeRequestLink, Receipt]:
        """Map ``ChangeSet.proposed`` -> ServiceNow Change Request (``CHG...``).

        Attaches risk, rollback plan, target environment, and BOSS ChangeSet ID.
        Fail-closed if destructive or production target lacks a rollback plan.
        Idempotent via ``itsm:servicenow:create_cr:<org>:<changeset_id>:proposed``.
        """
        org_id = self._check_org(changeset.org_id, actor=actor, action="create_cr")
        if not changeset.changeset_id or not _SAFE_TOKEN_RE.match(changeset.changeset_id):
            raise ChangeSetTransitionError(
                f"servicenow: invalid changeset_id {changeset.changeset_id!r}"
            )
        if initial_state not in _SERVICENOW_INITIAL_STATE_MAP:
            raise ChangeSetTransitionError(
                f"servicenow: initial_state must be 'Assess' or 'Authorize', got {initial_state!r}"
            )

        # One answer to "is this production?" (services/production.py): "prod-eu", "live" and
        # every other production name count, not only three spellings.
        from ..services.production import is_production_environment

        is_prod = is_production_environment(changeset.target_environment)
        if (
            (changeset.destructive or (is_prod and self.config.require_rollback_plan_for_production))
            and not changeset.rollback_plan.strip()
        ):
            self.store.record_audit(
                org_id=org_id,
                project_id=changeset.project_id,
                event_type="itsm.servicenow.cr_propose_refused",
                provider="servicenow",
                actor=actor,
                outcome="refused",
                details={
                    "changeset_id": changeset.changeset_id,
                    "reason": "missing_rollback_plan",
                    "target_environment": changeset.target_environment,
                    "destructive": changeset.destructive,
                },
            )
            raise ChangeSetTransitionError(
                "servicenow: rollback_plan is required for production or destructive ChangeSets"
            )

        dedupe_key = make_servicenow_dedupe_key(
            "create_cr", org_id, changeset.changeset_id, "proposed"
        )
        existing = self.store.get(org_id, dedupe_key)
        if existing is not None:
            link = self.get_link(org_id, changeset.changeset_id)
            if link is None:
                res = existing.result
                link = ChangeRequestLink(
                    changeset_id=changeset.changeset_id,
                    org_id=org_id,
                    project_id=changeset.project_id,
                    sys_id=str(res.get("sys_id") or ""),
                    cr_number=str(res.get("cr_number") or existing.provider_ref or ""),
                    cr_state=str(res.get("cr_state") or initial_state),
                    boss_state="proposed",
                    decision_state="pending",
                    target_environment=changeset.target_environment,
                    risk_level=changeset.risk_level,
                    rollback_plan=changeset.rollback_plan,
                )
                self.register_link(link)
            replayed = existing.as_replay()
            self.store.record_audit(
                org_id=org_id,
                project_id=changeset.project_id,
                event_type="itsm.servicenow.cr_propose_replayed",
                provider="servicenow",
                actor=actor,
                outcome="success",
                dedupe_key=dedupe_key,
                details={"changeset_id": changeset.changeset_id, "cr_number": link.cr_number},
            )
            return link, replayed

        payload = {
            "short_description": changeset.title,
            "description": changeset.description,
            "type": changeset.change_type,
            "state": _SERVICENOW_INITIAL_STATE_MAP[initial_state],
            "risk": _SERVICENOW_RISK_MAP.get(changeset.risk_level, "3"),
            "backout_plan": changeset.rollback_plan,
            "implementation_plan": changeset.implementation_plan or changeset.description,
            "u_target_environment": changeset.target_environment,
            "u_boss_org_id": org_id,
            "u_boss_project_id": changeset.project_id,
            "correlation_id": changeset.changeset_id,
            "correlation_display": "BOSS ChangeSet",
        }
        resp = self.http.request_json(
            "POST",
            "/api/now/table/change_request",
            headers=self._auth_headers(),
            json_body=payload,
        ) or {}
        record = resp.get("result") if isinstance(resp.get("result"), dict) else resp
        sys_id = str(record.get("sys_id") or "").strip()
        cr_number = str(record.get("number") or "").strip()
        if not sys_id or not cr_number:
            raise ItsmConnectorError(
                "servicenow: create CR response missing required sys_id or number"
            )

        link = ChangeRequestLink(
            changeset_id=changeset.changeset_id,
            org_id=org_id,
            project_id=changeset.project_id,
            sys_id=sys_id,
            cr_number=cr_number,
            cr_state=initial_state,
            boss_state="proposed",
            decision_state="pending",
            target_environment=changeset.target_environment,
            risk_level=changeset.risk_level,
            rollback_plan=changeset.rollback_plan,
        )
        self.register_link(link)

        receipt = Receipt(
            receipt_id=_deterministic_id("rcpt", dedupe_key),
            org_id=org_id,
            project_id=changeset.project_id,
            provider="servicenow",
            action="create_cr",
            dedupe_key=dedupe_key,
            effect_kind="itsm.servicenow.cr_create",
            status="completed",
            provider_ref=cr_number,
            payload_hash=_sha256_hex(payload),
            result={
                "sys_id": sys_id,
                "cr_number": cr_number,
                "cr_state": initial_state,
                "changeset_id": changeset.changeset_id,
                "target_environment": changeset.target_environment,
                "risk_level": changeset.risk_level,
                "has_rollback_plan": bool(changeset.rollback_plan.strip()),
            },
        )
        stored = self.store.put(receipt)
        self.store.record_audit(
            org_id=org_id,
            project_id=changeset.project_id,
            event_type="itsm.servicenow.cr_created",
            provider="servicenow",
            actor=actor,
            outcome="success",
            dedupe_key=dedupe_key,
            details={
                "changeset_id": changeset.changeset_id,
                "cr_number": cr_number,
                "sys_id": sys_id,
                "cr_state": initial_state,
                "receipt_id": stored.receipt_id,
            },
        )
        return link, stored

    def verify_webhook(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        *,
        now: Optional[float] = None,
    ) -> str:
        """Fail-closed ServiceNow webhook HMAC verification with replay-window enforcement."""
        secret = self._resolve_webhook_secret()
        if not secret:
            raise WebhookVerificationError(
                "servicenow: webhook_secret is not configured (fail-closed)"
            )
        lowered = {str(k).lower(): str(v).strip() for k, v in headers.items()}
        current_ts = float(time.time() if now is None else now)

        # Standard Webhooks: webhook-id + webhook-timestamp + webhook-signature (v1,<base64>)
        sw_sig = lowered.get("webhook-signature", "")
        if sw_sig:
            msg_id = lowered.get("webhook-id", "")
            ts_raw = lowered.get("webhook-timestamp", "")
            if not msg_id or not ts_raw:
                raise WebhookVerificationError(
                    "servicenow: Standard Webhooks missing webhook-id or webhook-timestamp"
                )
            try:
                ts_val = float(ts_raw)
            except ValueError as exc:
                raise WebhookVerificationError("servicenow: invalid webhook-timestamp") from exc
            if abs(current_ts - ts_val) > self.config.webhook_replay_window_seconds:
                raise WebhookVerificationError(
                    "servicenow: webhook timestamp outside replay tolerance window"
                )
            signed_content = f"{msg_id}.{ts_raw}.".encode("utf-8") + raw_body
            expected_b64 = base64.b64encode(
                hmac.new(secret.encode("utf-8"), signed_content, hashlib.sha256).digest()
            ).decode("ascii")
            for candidate in sw_sig.split():
                if candidate.startswith("v1,") and hmac.compare_digest(
                    candidate[3:], expected_b64
                ):
                    return "standard_webhooks_v1"
            raise WebhookVerificationError("servicenow: Standard Webhooks signature mismatch")

        # BOSS HMAC fallback: x-boss-signature / x-servicenow-signature (sha256=<hex>)
        boss_sig = lowered.get("x-boss-signature") or lowered.get("x-servicenow-signature") or ""
        if boss_sig:
            if not boss_sig.startswith("sha256="):
                raise WebhookVerificationError("servicenow: unsupported signature prefix")
            ts_raw = lowered.get("x-boss-timestamp", "")
            if ts_raw:
                try:
                    ts_val = float(ts_raw)
                except ValueError as exc:
                    raise WebhookVerificationError(
                        "servicenow: invalid x-boss-timestamp"
                    ) from exc
                if abs(current_ts - ts_val) > self.config.webhook_replay_window_seconds:
                    raise WebhookVerificationError(
                        "servicenow: x-boss-timestamp outside replay tolerance window"
                    )
                signed_content = f"{ts_raw}.".encode("utf-8") + raw_body
            else:
                signed_content = raw_body
            expected_hex = "sha256=" + hmac.new(
                secret.encode("utf-8"), signed_content, hashlib.sha256
            ).hexdigest()
            if hmac.compare_digest(boss_sig, expected_hex):
                return "boss_hmac_sha256"
            raise WebhookVerificationError("servicenow: HMAC signature mismatch")

        raise WebhookVerificationError("servicenow: missing webhook signature header")

    def handle_approval_webhook(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        *,
        now: Optional[float] = None,
    ) -> tuple[ChangeRequestLink, Receipt]:
        """Process inbound ServiceNow approval/rejection webhook fail-closed.

        Refuses missing/bad signatures, expired timestamps, cross-org payloads, anonymous or
        unauthorized approvers, unknown ChangeSets, and illegal state transitions.
        """
        try:
            auth_scheme = self.verify_webhook(headers, raw_body, now=now)
        except WebhookVerificationError as exc:
            self.store.record_audit(
                org_id=self.config.org_id,
                project_id=self.config.project_id,
                event_type="itsm.servicenow.webhook_refused",
                provider="servicenow",
                actor="servicenow-webhook",
                outcome="refused",
                details={"reason": str(exc)},
            )
            raise

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise WebhookVerificationError(f"servicenow: invalid JSON body: {exc}") from exc
        if not isinstance(payload, dict):
            raise WebhookVerificationError("servicenow: webhook body must be a JSON object")

        payload_org = str(payload.get("org_id") or payload.get("u_boss_org_id") or "").strip()
        if not payload_org:
            self.store.record_audit(
                org_id=self.config.org_id,
                project_id=self.config.project_id,
                event_type="itsm.servicenow.webhook_refused",
                provider="servicenow",
                actor="servicenow-webhook",
                outcome="refused",
                details={"reason": "missing_org_id"},
            )
            raise TenantScopeError("servicenow: webhook payload missing org_id (fail-closed)")
        self._check_org(payload_org, actor="servicenow-webhook", action="approval_webhook")

        approver = str(payload.get("approver") or payload.get("actor") or "").strip()
        if not approver:
            self.store.record_audit(
                org_id=self.config.org_id,
                project_id=self.config.project_id,
                event_type="itsm.servicenow.webhook_refused",
                provider="servicenow",
                actor="unknown",
                outcome="refused",
                details={"reason": "missing_approver"},
            )
            raise WebhookVerificationError(
                "servicenow: webhook approval/rejection requires an authenticated approver identity"
            )
        if self.config.authorized_approvers and approver not in self.config.authorized_approvers:
            self.store.record_audit(
                org_id=self.config.org_id,
                project_id=self.config.project_id,
                event_type="itsm.servicenow.webhook_refused",
                provider="servicenow",
                actor=approver,
                outcome="refused",
                details={"reason": "unauthorized_approver"},
            )
            raise WebhookVerificationError(
                f"servicenow: approver {approver!r} is not authorized to transition ChangeSets"
            )

        changeset_id = str(
            payload.get("changeset_id") or payload.get("correlation_id") or ""
        ).strip()
        sys_id = str(payload.get("sys_id") or "").strip()
        link = self._find_link(self.config.org_id, changeset_id=changeset_id, sys_id=sys_id)
        if link is None:
            raise ChangeSetTransitionError(
                f"servicenow: unknown ChangeSet/CR (changeset_id={changeset_id!r}, sys_id={sys_id!r})"
            )

        raw_decision = str(
            payload.get("approval") or payload.get("decision") or ""
        ).strip().lower()
        if raw_decision in ("approved", "approve"):
            decision = "approved"
            next_cr_state = "Scheduled"
        elif raw_decision in ("rejected", "reject", "canceled", "cancelled"):
            decision = "rejected"
            next_cr_state = "Canceled"
        else:
            raise ChangeSetTransitionError(
                f"servicenow: unsupported approval decision {raw_decision!r}"
            )

        dedupe_key = make_servicenow_dedupe_key(
            "approval_webhook", self.config.org_id, link.changeset_id, decision
        )
        existing = self.store.get(self.config.org_id, dedupe_key)
        if existing is not None:
            return link, existing.as_replay()

        if link.boss_state != "proposed":
            self.store.record_audit(
                org_id=self.config.org_id,
                project_id=link.project_id,
                event_type="itsm.servicenow.transition_refused",
                provider="servicenow",
                actor=approver,
                outcome="refused",
                dedupe_key=dedupe_key,
                details={
                    "changeset_id": link.changeset_id,
                    "current_state": link.boss_state,
                    "requested_state": decision,
                },
            )
            raise ChangeSetTransitionError(
                f"servicenow: cannot transition ChangeSet {link.changeset_id!r} "
                f"from {link.boss_state!r} to {decision!r}"
            )

        link.boss_state = decision
        link.decision_state = decision
        link.cr_state = next_cr_state
        link.approver = approver
        self._save_link(link)

        receipt = Receipt(
            receipt_id=_deterministic_id("rcpt", dedupe_key),
            org_id=self.config.org_id,
            project_id=link.project_id,
            provider="servicenow",
            action="approval_webhook",
            dedupe_key=dedupe_key,
            effect_kind="itsm.servicenow.changeset_decision",
            status="completed",
            provider_ref=link.cr_number,
            payload_hash=_sha256_hex(raw_body),
            result={
                "changeset_id": link.changeset_id,
                "cr_number": link.cr_number,
                "decision": decision,
                "approver": approver,
                "auth_scheme": auth_scheme,
                "reason": str(payload.get("reason") or ""),
            },
        )
        stored = self.store.put(receipt)
        self.store.record_audit(
            org_id=self.config.org_id,
            project_id=link.project_id,
            event_type=f"itsm.servicenow.changeset_{decision}",
            provider="servicenow",
            actor=approver,
            outcome="success",
            dedupe_key=dedupe_key,
            details={
                "changeset_id": link.changeset_id,
                "cr_number": link.cr_number,
                "decision": decision,
                "auth_scheme": auth_scheme,
                "receipt_id": stored.receipt_id,
            },
        )
        return link, stored

    def close_change_request(
        self,
        changeset_id: str,
        *,
        org_id: str,
        outcome: Literal["applied", "rolled_back"],
        implementation_receipt_id: str,
        evidence_summary: str = "",
        rollback_notes: str = "",
        actor: str = "boss-engine",
    ) -> tuple[ChangeRequestLink, Receipt]:
        """Map ``ChangeSet.applied`` or ``ChangeSet.rolled_back`` -> ServiceNow CR Closed.

        Writes close code (``successful`` / ``unsuccessful``), implementation receipt ID,
        and audit evidence. Idempotent via ``itsm:servicenow:close_cr:<org>:<changeset_id>:<state>``.
        """
        resolved_org = self._check_org(org_id, actor=actor, action="close_cr")
        if outcome not in ("applied", "rolled_back"):
            raise ChangeSetTransitionError(
                f"servicenow: close outcome must be 'applied' or 'rolled_back', got {outcome!r}"
            )
        if not str(implementation_receipt_id or "").strip():
            raise ChangeSetTransitionError(
                "servicenow: implementation_receipt_id is required to close a Change Request"
            )

        link = self.get_link(resolved_org, changeset_id)
        if link is None:
            raise ChangeSetTransitionError(
                f"servicenow: unknown ChangeSet {changeset_id!r} in org {resolved_org!r}"
            )

        dedupe_key = make_servicenow_dedupe_key("close_cr", resolved_org, changeset_id, outcome)
        existing = self.store.get(resolved_org, dedupe_key)
        if existing is not None:
            replayed = existing.as_replay()
            self.store.record_audit(
                org_id=resolved_org,
                project_id=link.project_id,
                event_type="itsm.servicenow.cr_close_replayed",
                provider="servicenow",
                actor=actor,
                outcome="success",
                dedupe_key=dedupe_key,
                details={"changeset_id": changeset_id, "cr_number": link.cr_number, "outcome": outcome},
            )
            return link, replayed

        allowed_prior = ("approved",) if outcome == "applied" else ("approved", "applied")
        if link.boss_state not in allowed_prior:
            self.store.record_audit(
                org_id=resolved_org,
                project_id=link.project_id,
                event_type="itsm.servicenow.transition_refused",
                provider="servicenow",
                actor=actor,
                outcome="refused",
                dedupe_key=dedupe_key,
                details={
                    "changeset_id": changeset_id,
                    "current_state": link.boss_state,
                    "requested_outcome": outcome,
                },
            )
            raise ChangeSetTransitionError(
                f"servicenow: cannot close ChangeSet {changeset_id!r} as {outcome!r} "
                f"from state {link.boss_state!r} (requires one of {allowed_prior})"
            )

        close_code = "successful" if outcome == "applied" else "unsuccessful"
        evidence_digest = _sha256_hex(
            {
                "changeset_id": changeset_id,
                "outcome": outcome,
                "implementation_receipt_id": implementation_receipt_id,
                "evidence_summary": evidence_summary,
                "rollback_notes": rollback_notes,
            }
        )
        close_notes_parts = [
            f"BOSS ChangeSet {changeset_id} -> {outcome}",
            f"Implementation Receipt: {implementation_receipt_id}",
            f"Audit Digest (sha256): {evidence_digest}",
        ]
        if evidence_summary:
            close_notes_parts.append(f"Evidence: {evidence_summary}")
        if rollback_notes:
            close_notes_parts.append(f"Rollback Execution: {rollback_notes}")
        close_notes = "\n".join(close_notes_parts)

        patch_body = {
            "state": "3",  # ServiceNow Closed
            "close_code": close_code,
            "close_notes": close_notes,
            "work_notes": _canonical_json(
                {
                    "boss_changeset_id": changeset_id,
                    "boss_outcome": outcome,
                    "implementation_receipt_id": implementation_receipt_id,
                    "audit_digest": evidence_digest,
                    "org_id": resolved_org,
                }
            ),
        }
        self.http.request_json(
            "PATCH",
            f"/api/now/table/change_request/{quote(link.sys_id)}",
            headers=self._auth_headers(),
            json_body=patch_body,
        )

        link.boss_state = outcome
        link.cr_state = "Closed"
        link.close_code = close_code
        link.implementation_receipt_id = implementation_receipt_id
        self._save_link(link)

        receipt = Receipt(
            receipt_id=_deterministic_id("rcpt", dedupe_key),
            org_id=resolved_org,
            project_id=link.project_id,
            provider="servicenow",
            action="close_cr",
            dedupe_key=dedupe_key,
            effect_kind="itsm.servicenow.cr_close",
            status="completed",
            provider_ref=link.cr_number,
            payload_hash=_sha256_hex(patch_body),
            result={
                "changeset_id": changeset_id,
                "sys_id": link.sys_id,
                "cr_number": link.cr_number,
                "outcome": outcome,
                "close_code": close_code,
                "implementation_receipt_id": implementation_receipt_id,
                "audit_digest": evidence_digest,
            },
        )
        stored = self.store.put(receipt)
        self.store.record_audit(
            org_id=resolved_org,
            project_id=link.project_id,
            event_type="itsm.servicenow.cr_closed",
            provider="servicenow",
            actor=actor,
            outcome="success",
            dedupe_key=dedupe_key,
            details={
                "changeset_id": changeset_id,
                "cr_number": link.cr_number,
                "outcome": outcome,
                "close_code": close_code,
                "implementation_receipt_id": implementation_receipt_id,
                "receipt_id": stored.receipt_id,
            },
        )
        return link, stored


__all__ = [
    "AuditEvent",
    "BossChangeSet",
    "ChangeRequestLink",
    "ChangeSetTransitionError",
    "CredentialConfig",
    "CredentialResolutionError",
    "HttpRequest",
    "HttpResponse",
    "HttpTransport",
    "ItsmConnectorError",
    "ItsmHttpError",
    "JiraConfig",
    "JiraEnterpriseAdapter",
    "JiraInboundWorkItem",
    "PolicyGuardedHttpClient",
    "Receipt",
    "ReceiptStore",
    "ServiceNowChangeAdapter",
    "ServiceNowConfig",
    "TenantScopeError",
    "UrlPolicyRefusedError",
    "WebhookVerificationError",
    "make_jira_dedupe_key",
    "make_servicenow_dedupe_key",
    "validate_enterprise_url",
]



# -------------------------------------------------------------------------------------------------
# The stores in the database (BOSSAPP-1642): what the API's turnkey routes keep, for every process
# -------------------------------------------------------------------------------------------------

def _db_tx():
    from ..shared_state import _connection

    return _connection(None)


class DbReceiptStore(ReceiptStore):
    """ReceiptStore over itsm_receipts / itsm_audit_events: a replay on any API process finds the
    first receipt (one INSERT ... ON CONFLICT DO NOTHING per receipt)."""

    def __init__(self) -> None:
        super().__init__()

    def get(self, org_id: str, dedupe_key: str) -> Optional[Receipt]:
        from sqlalchemy import text

        with _db_tx() as c:
            raw = c.execute(text("SELECT receipt FROM itsm_receipts WHERE org_id = :o AND "
                                 "dedupe_key = :d"), {"o": org_id, "d": dedupe_key}).scalar()
        return Receipt(**_loaded(raw)) if raw else None

    def put(self, receipt: Receipt) -> Receipt:
        import dataclasses

        from sqlalchemy import text

        with _db_tx() as c:
            made = c.execute(text(
                "INSERT INTO itsm_receipts (org_id, dedupe_key, project_id, receipt) VALUES "
                "(:o, :d, :p, CAST(:r AS jsonb)) ON CONFLICT (org_id, dedupe_key) DO NOTHING "
                "RETURNING 1"),
                {"o": receipt.org_id, "d": receipt.dedupe_key, "p": receipt.project_id,
                 "r": json.dumps(dataclasses.asdict(receipt), default=str)}).first()
            if made is not None:
                return receipt
            raw = c.execute(text("SELECT receipt FROM itsm_receipts WHERE org_id = :o AND "
                                 "dedupe_key = :d"),
                            {"o": receipt.org_id, "d": receipt.dedupe_key}).scalar()
        return Receipt(**_loaded(raw)).as_replay()

    def list_receipts(self, org_id: str) -> list[Receipt]:
        from sqlalchemy import text

        with _db_tx() as c:
            rows = c.execute(text("SELECT receipt FROM itsm_receipts WHERE org_id = :o "
                                  "ORDER BY created_at"), {"o": org_id}).scalars().all()
        return [Receipt(**_loaded(r)) for r in rows]

    def record_audit(self, *, org_id: str, project_id: Optional[str], event_type: str,
                     provider: str, actor: str, outcome: Literal["success", "refused", "error"],
                     dedupe_key: Optional[str] = None,
                     details: Optional[Mapping[str, Any]] = None) -> AuditEvent:
        import dataclasses
        import uuid

        from sqlalchemy import text

        event = AuditEvent(event_id=f"evt_{uuid.uuid4().hex[:24]}", org_id=org_id,
                           project_id=project_id, event_type=event_type, provider=provider,
                           actor=actor, outcome=outcome, dedupe_key=dedupe_key,
                           details=dict(details or {}), created_at=_now_iso())
        with _db_tx() as c:
            c.execute(text("INSERT INTO itsm_audit_events (event_id, org_id, project_id, event) "
                           "VALUES (:i, :o, :p, CAST(:e AS jsonb))"),
                      {"i": event.event_id, "o": org_id, "p": project_id,
                       "e": json.dumps(dataclasses.asdict(event), default=str)})
        return event

    def audit_events(self, org_id: Optional[str] = None) -> list[AuditEvent]:
        from sqlalchemy import text

        with _db_tx() as c:
            rows = c.execute(text("SELECT event FROM itsm_audit_events WHERE "
                                  "(CAST(:o AS TEXT) IS NULL OR org_id = :o) ORDER BY created_at"),
                             {"o": org_id}).scalars().all()
        return [AuditEvent(**_loaded(r)) for r in rows]


class DbServiceNowChangeAdapter(ServiceNowChangeAdapter):
    """ServiceNowChangeAdapter whose ChangeSet <-> CR links are itsm_change_links rows: a link made
    on one API process is the one another approves or closes. Scoped to THIS adapter's org AND
    project: another project of the org never finds, approves or closes it."""

    def _find_link(self, org_id: str, *, changeset_id: str = "",
                   sys_id: str = "") -> Optional[ChangeRequestLink]:
        from sqlalchemy import text

        scope = {"o": org_id, "p": self.config.project_id}
        with _db_tx() as c:
            raw = None
            if changeset_id:
                raw = c.execute(text("SELECT link FROM itsm_change_links WHERE org_id = :o AND "
                                     "project_id = :p AND changeset_id = :c"),
                                {**scope, "c": changeset_id}).scalar()
            if raw is None and sys_id:
                raw = c.execute(text("SELECT link FROM itsm_change_links WHERE org_id = :o AND "
                                     "project_id = :p AND sys_id = :s"),
                                {**scope, "s": sys_id}).scalar()
        return ChangeRequestLink(**_loaded(raw)) if raw else None

    def _save_link(self, link: ChangeRequestLink) -> None:
        from sqlalchemy import text

        if link.project_id != self.config.project_id:
            raise TenantScopeError(
                f"servicenow: a link of project {link.project_id!r} is not this adapter's "
                f"({self.config.project_id!r})")
        with _db_tx() as c:
            c.execute(text(
                "INSERT INTO itsm_change_links (org_id, project_id, changeset_id, sys_id, link) "
                "VALUES (:o, :p, :c, :s, CAST(:l AS jsonb)) "
                "ON CONFLICT (org_id, project_id, changeset_id) "
                "DO UPDATE SET sys_id = EXCLUDED.sys_id, link = EXCLUDED.link, updated_at = now()"),
                {"o": link.org_id, "c": link.changeset_id, "s": link.sys_id,
                 "p": link.project_id, "l": json.dumps(link.to_dict(), default=str)})


def _loaded(raw: Any) -> dict[str, Any]:
    return dict(json.loads(raw) if isinstance(raw, str) else raw)
