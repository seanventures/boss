"""Policy-guarded alert & observability connector adapters for the AI SRE Incident Squad (BOSSAPP-910).

Covers all five SRE ecosystem tools behind a strict policy boundary:
  1. PagerDuty  — webhook alert parse + ack / resolve receipts
  2. Opsgenie   — webhook alert parse + ack / close receipts
  3. Datadog    — monitor webhook parse + event / downtime receipts
  4. Grafana    — alerting webhook parse + annotation receipts
  5. Sentry     — issue/error webhook parse + resolve / comment receipts

Hard rules enforced here:
  * Zero raw unguarded external network calls — outbound effects flow only through a
    policy-guarded ``SRETransport`` (defaulting to a fail-closed ``DryRunSRETransport``).
  * Every external action is represented by an ``SREActionReceipt`` with a unique,
    deterministic ``dedupe_key`` and canonical ``payload_hash``. Replaying an action
    with the same ``dedupe_key`` returns the original receipt without duplicating effects.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Protocol
from uuid import uuid4

SUPPORTED_PROVIDERS = frozenset({"pagerduty", "opsgenie", "datadog", "grafana", "sentry"})

DEFAULT_ALLOWED_ACTIONS = frozenset({
    "ack",
    "resolve",
    "close",
    "event",
    "downtime",
    "annotation",
    "comment",
})


class PolicyViolationError(PermissionError):
    """Raised when an SRE adapter call violates the configured AdapterPolicy."""


def _now_iso(now: Optional[datetime] = None) -> str:
    ts = now or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.isoformat()


def _canonical_hash(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _normalize_severity(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if val in ("critical", "crit", "p1", "sev1", "fatal", "emergency", "high_urgency", "error"):
        return "critical"
    if val in ("high", "p2", "sev2", "alert", "major"):
        return "high"
    if val in ("warning", "warn", "p3", "sev3", "medium", "low_urgency"):
        return "warning"
    if val in ("info", "informational", "p4", "p5", "sev4", "low", "ok", "recovered"):
        return "info"
    return "high"


def _normalize_status(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if val in ("resolved", "closed", "ok", "recovered", "incident.resolved", "close"):
        return "resolved"
    if val in ("acknowledged", "ack", "incident.acknowledged", "acknowledge"):
        return "acknowledged"
    return "firing"


def _parse_tags(raw_tags: Any) -> dict[str, str]:
    labels: dict[str, str] = {}
    if isinstance(raw_tags, Mapping):
        for k, v in raw_tags.items():
            labels[str(k)] = str(v)
        return labels
    if isinstance(raw_tags, str):
        items: list[Any] = [part.strip() for part in raw_tags.split(",") if part.strip()]
    elif isinstance(raw_tags, (list, tuple)):
        items = list(raw_tags)
    else:
        return labels
    for item in items:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            k, v = str(item[0]).strip(), str(item[1]).strip()
            if k:
                labels[k] = v
            continue
        text_item = str(item).strip()
        if not text_item:
            continue
        if ":" in text_item:
            k, v = text_item.split(":", 1)
            labels[k.strip()] = v.strip()
        elif "=" in text_item:
            k, v = text_item.split("=", 1)
            labels[k.strip()] = v.strip()
        else:
            labels[text_item] = "true"
    return labels


@dataclass(frozen=True)
class NormalizedAlert:
    """Canonical alert parsed from any supported SRE webhook."""

    provider: str
    external_id: str
    dedupe_key: str
    title: str
    service: str
    environment: str
    severity: str
    status: str
    route: Optional[str] = None
    error_signature: Optional[str] = None
    summary: str = ""
    url: Optional[str] = None
    labels: dict[str, str] = field(default_factory=dict)
    occurred_at: str = field(default_factory=_now_iso)
    raw_fingerprint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "external_id": self.external_id,
            "dedupe_key": self.dedupe_key,
            "title": self.title,
            "service": self.service,
            "environment": self.environment,
            "severity": self.severity,
            "status": self.status,
            "route": self.route,
            "error_signature": self.error_signature,
            "summary": self.summary,
            "url": self.url,
            "labels": dict(self.labels),
            "occurred_at": self.occurred_at,
            "raw_fingerprint": self.raw_fingerprint,
        }


@dataclass(frozen=True)
class AdapterPolicy:
    """Explicit deterministic policy guard for SRE alert/observability connectors."""

    allowed_providers: frozenset[str] = SUPPORTED_PROVIDERS
    allowed_actions: frozenset[str] = DEFAULT_ALLOWED_ACTIONS
    allow_external_transport: bool = False
    require_approval_for_actions: frozenset[str] = frozenset()
    max_actions_per_incident: int = 20

    def validate(
        self,
        *,
        provider: str,
        action: str,
        approval_id: Optional[str] = None,
        external_transport: bool = False,
        existing_incident_actions: int = 0,
    ) -> None:
        if provider not in self.allowed_providers:
            raise PolicyViolationError(f"SRE provider '{provider}' is not permitted by adapter policy")
        if action not in self.allowed_actions:
            raise PolicyViolationError(
                f"SRE action '{action}' on provider '{provider}' is blocked by adapter policy"
            )
        if external_transport and not self.allow_external_transport:
            raise PolicyViolationError(
                f"External network transport for '{provider}.{action}' is disabled by policy"
            )
        if action in self.require_approval_for_actions and not approval_id:
            raise PolicyViolationError(
                f"SRE action '{provider}.{action}' requires an explicit approval_id"
            )
        if existing_incident_actions >= self.max_actions_per_incident:
            raise PolicyViolationError(
                f"Incident action cap ({self.max_actions_per_incident}) reached for '{provider}.{action}'"
            )


@dataclass(frozen=True)
class SREActionReceipt:
    """Canonical auditable receipt for every outbound SRE adapter action."""

    receipt_id: str
    dedupe_key: str
    provider: str
    action: str
    effect_kind: str
    effect_scope: str
    payload_hash: str
    status: str
    replayed: bool
    provider_ref: str
    result: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "dedupe_key": self.dedupe_key,
            "provider": self.provider,
            "action": self.action,
            "effect_kind": self.effect_kind,
            "effect_scope": self.effect_scope,
            "payload_hash": self.payload_hash,
            "status": self.status,
            "replayed": self.replayed,
            "provider_ref": self.provider_ref,
            "result": dict(self.result),
            "created_at": self.created_at,
        }


class ReceiptLedger:
    """Idempotent receipt store enforcing unique dedupe_key across adapter actions."""

    def __init__(self) -> None:
        self._by_dedupe_key: dict[str, SREActionReceipt] = {}
        self._ordered: list[SREActionReceipt] = []

    def get(self, dedupe_key: str) -> Optional[SREActionReceipt]:
        return self._by_dedupe_key.get(dedupe_key)

    def record(self, receipt: SREActionReceipt) -> SREActionReceipt:
        existing = self._by_dedupe_key.get(receipt.dedupe_key)
        if existing is not None:
            return SREActionReceipt(
                receipt_id=existing.receipt_id,
                dedupe_key=existing.dedupe_key,
                provider=existing.provider,
                action=existing.action,
                effect_kind=existing.effect_kind,
                effect_scope=existing.effect_scope,
                payload_hash=existing.payload_hash,
                status=existing.status,
                replayed=True,
                provider_ref=existing.provider_ref,
                result=dict(existing.result),
                created_at=existing.created_at,
            )
        self._by_dedupe_key[receipt.dedupe_key] = receipt
        self._ordered.append(receipt)
        return receipt

    def count_for_scope(self, effect_scope: str) -> int:
        return sum(1 for r in self._ordered if r.effect_scope == effect_scope)

    def all(self) -> list[SREActionReceipt]:
        return list(self._ordered)


class SRETransport(Protocol):
    """Pluggable transport strictly behind the SREAdapterBase policy guard."""

    is_external: bool

    def dispatch(
        self,
        *,
        provider: str,
        action: str,
        payload: Mapping[str, Any],
        dedupe_key: str,
    ) -> dict[str, Any]: ...


class DryRunSRETransport:
    """Default zero-network transport that records policy-approved calls deterministically."""

    is_external: bool = False

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def dispatch(
        self,
        *,
        provider: str,
        action: str,
        payload: Mapping[str, Any],
        dedupe_key: str,
    ) -> dict[str, Any]:
        call = {
            "provider": provider,
            "action": action,
            "payload": dict(payload),
            "dedupe_key": dedupe_key,
        }
        self.calls.append(call)
        target = (
            payload.get("incident_id")
            or payload.get("alert_id")
            or payload.get("issue_id")
            or payload.get("monitor_id")
            or payload.get("dashboard_uid")
            or "default"
        )
        return {
            "provider_ref": f"{provider}:{action}:{target}",
            "mode": "dry_run",
            "accepted": True,
            "payload": dict(payload),
        }


class SREAdapterBase:
    """Base class for all policy-guarded SRE alert & observability adapters."""

    provider: str = ""

    def __init__(
        self,
        *,
        policy: Optional[AdapterPolicy] = None,
        receipts: Optional[ReceiptLedger] = None,
        transport: Optional[SRETransport] = None,
    ) -> None:
        self.policy = policy or AdapterPolicy()
        self.receipts = receipts if receipts is not None else ReceiptLedger()
        self.transport: SRETransport = transport if transport is not None else DryRunSRETransport()

    def parse_webhook(self, payload: Mapping[str, Any]) -> NormalizedAlert:
        raise NotImplementedError

    def _build_dedupe_key(
        self,
        *,
        action: str,
        target_id: str,
        incident_id: Optional[str] = None,
        payload_hash: str = "",
        explicit_dedupe_key: Optional[str] = None,
    ) -> str:
        if explicit_dedupe_key:
            return explicit_dedupe_key
        scope = incident_id or target_id
        suffix = f":{payload_hash[:12]}" if payload_hash and action in ("comment", "annotation", "event") else ""
        return f"sre:{self.provider}:{action}:{scope}:{target_id}{suffix}"

    def _execute_action(
        self,
        *,
        action: str,
        target_id: str,
        payload: Mapping[str, Any],
        incident_id: Optional[str] = None,
        approval_id: Optional[str] = None,
        dedupe_key: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> SREActionReceipt:
        effect_scope = f"incident:{incident_id or target_id}"
        payload_hash = _canonical_hash(payload)
        resolved_dedupe_key = self._build_dedupe_key(
            action=action,
            target_id=target_id,
            incident_id=incident_id,
            payload_hash=payload_hash,
            explicit_dedupe_key=dedupe_key,
        )

        # Idempotent dedupe check BEFORE executing transport: never duplicate side effects.
        existing = self.receipts.get(resolved_dedupe_key)
        if existing is not None:
            return self.receipts.record(existing)

        self.policy.validate(
            provider=self.provider,
            action=action,
            approval_id=approval_id,
            external_transport=bool(getattr(self.transport, "is_external", False)),
            existing_incident_actions=self.receipts.count_for_scope(effect_scope),
        )

        result = self.transport.dispatch(
            provider=self.provider,
            action=action,
            payload=payload,
            dedupe_key=resolved_dedupe_key,
        )
        receipt = SREActionReceipt(
            receipt_id=f"rcpt_sre_{uuid4().hex[:12]}",
            dedupe_key=resolved_dedupe_key,
            provider=self.provider,
            action=action,
            effect_kind=f"sre.{self.provider}.{action}",
            effect_scope=effect_scope,
            payload_hash=payload_hash,
            status="succeeded",
            replayed=False,
            provider_ref=str(result.get("provider_ref") or f"{self.provider}:{target_id}"),
            result=dict(result),
            created_at=_now_iso(now),
        )
        return self.receipts.record(receipt)


# ── 1. PagerDuty ─────────────────────────────────────────────────────────────────────────────

class PagerDutyAdapter(SREAdapterBase):
    """PagerDuty webhook alert intake + ack/resolve receipt actions."""

    provider = "pagerduty"

    def parse_webhook(self, payload: Mapping[str, Any]) -> NormalizedAlert:
        # Supports PagerDuty v3 (`event.data`) and v2 (`messages[0].incident`) payloads.
        event = payload.get("event") if isinstance(payload.get("event"), Mapping) else None
        if event:
            event_type = str(event.get("event_type") or "incident.triggered")
            data = event.get("data") if isinstance(event.get("data"), Mapping) else {}
            occurred_at = str(event.get("occurred_at") or _now_iso())
        else:
            messages = payload.get("messages") or []
            msg0 = messages[0] if isinstance(messages, list) and messages else {}
            event_type = str(msg0.get("event") or payload.get("event_type") or "incident.triggered")
            data = msg0.get("incident") if isinstance(msg0.get("incident"), Mapping) else payload
            occurred_at = str(msg0.get("created_on") or payload.get("created_at") or _now_iso())

        ext_id = str(data.get("id") or data.get("incident_key") or "pd-unknown")
        service_obj = data.get("service") if isinstance(data.get("service"), Mapping) else {}
        service = str(service_obj.get("summary") or service_obj.get("name") or data.get("service") or "unknown-service")
        custom = data.get("custom_details") if isinstance(data.get("custom_details"), Mapping) else {}
        labels = _parse_tags(data.get("labels") or custom)
        environment = str(custom.get("environment") or labels.get("env") or labels.get("environment") or "production")
        title = str(data.get("title") or data.get("summary") or f"PagerDuty incident {ext_id}")
        route = custom.get("route") or labels.get("route")
        err_sig = custom.get("error_signature") or custom.get("exception")
        urgency = data.get("urgency") or custom.get("severity") or "critical"
        status = _normalize_status(data.get("status") or event_type)
        fp = _canonical_hash({"provider": self.provider, "id": ext_id, "event": event_type})
        dedupe_key = f"alert:pagerduty:{ext_id}:{event_type}"
        return NormalizedAlert(
            provider=self.provider,
            external_id=ext_id,
            dedupe_key=dedupe_key,
            title=title,
            service=service,
            environment=environment,
            severity=_normalize_severity(urgency),
            status=status,
            route=str(route) if route else None,
            error_signature=str(err_sig) if err_sig else None,
            summary=str(data.get("description") or title),
            url=str(data.get("html_url")) if data.get("html_url") else None,
            labels=labels,
            occurred_at=occurred_at,
            raw_fingerprint=fp[:16],
        )

    def ack(
        self,
        *,
        external_incident_id: str,
        actor: str,
        incident_id: Optional[str] = None,
        note: str = "",
        dedupe_key: Optional[str] = None,
        approval_id: Optional[str] = None,
    ) -> SREActionReceipt:
        return self._execute_action(
            action="ack",
            target_id=external_incident_id,
            incident_id=incident_id,
            payload={"incident_id": external_incident_id, "status": "acknowledged", "actor": actor, "note": note},
            dedupe_key=dedupe_key,
            approval_id=approval_id,
        )

    def resolve(
        self,
        *,
        external_incident_id: str,
        actor: str,
        resolution: str,
        incident_id: Optional[str] = None,
        dedupe_key: Optional[str] = None,
        approval_id: Optional[str] = None,
    ) -> SREActionReceipt:
        return self._execute_action(
            action="resolve",
            target_id=external_incident_id,
            incident_id=incident_id,
            payload={
                "incident_id": external_incident_id,
                "status": "resolved",
                "actor": actor,
                "resolution": resolution,
            },
            dedupe_key=dedupe_key,
            approval_id=approval_id,
        )


# ── 2. Opsgenie ──────────────────────────────────────────────────────────────────────────────

class OpsgenieAdapter(SREAdapterBase):
    """Opsgenie webhook alert intake + ack/close receipt actions."""

    provider = "opsgenie"

    def parse_webhook(self, payload: Mapping[str, Any]) -> NormalizedAlert:
        action = str(payload.get("action") or "Create")
        alert = payload.get("alert") if isinstance(payload.get("alert"), Mapping) else payload
        ext_id = str(alert.get("alertId") or alert.get("id") or alert.get("alias") or "og-unknown")
        details = alert.get("details") if isinstance(alert.get("details"), Mapping) else {}
        labels = _parse_tags(alert.get("tags"))
        labels.update({str(k): str(v) for k, v in details.items()})
        service = str(details.get("service") or labels.get("service") or alert.get("entity") or "unknown-service")
        environment = str(details.get("environment") or labels.get("env") or "production")
        title = str(alert.get("message") or f"Opsgenie alert {ext_id}")
        route = details.get("route") or labels.get("route")
        err_sig = details.get("error_signature") or details.get("exception")
        priority = alert.get("priority") or "P1"
        status = _normalize_status(action)
        fp = _canonical_hash({"provider": self.provider, "id": ext_id, "action": action})
        dedupe_key = f"alert:opsgenie:{ext_id}:{action.lower()}"
        return NormalizedAlert(
            provider=self.provider,
            external_id=ext_id,
            dedupe_key=dedupe_key,
            title=title,
            service=service,
            environment=environment,
            severity=_normalize_severity(priority),
            status=status,
            route=str(route) if route else None,
            error_signature=str(err_sig) if err_sig else None,
            summary=str(alert.get("description") or title),
            url=str(alert.get("source")) if str(alert.get("source") or "").startswith("http") else None,
            labels=labels,
            occurred_at=str(alert.get("createdAt") or _now_iso()),
            raw_fingerprint=fp[:16],
        )

    def ack(
        self,
        *,
        alert_id: str,
        actor: str,
        incident_id: Optional[str] = None,
        note: str = "",
        dedupe_key: Optional[str] = None,
        approval_id: Optional[str] = None,
    ) -> SREActionReceipt:
        return self._execute_action(
            action="ack",
            target_id=alert_id,
            incident_id=incident_id,
            payload={"alert_id": alert_id, "user": actor, "note": note},
            dedupe_key=dedupe_key,
            approval_id=approval_id,
        )

    def close(
        self,
        *,
        alert_id: str,
        actor: str,
        note: str = "",
        incident_id: Optional[str] = None,
        dedupe_key: Optional[str] = None,
        approval_id: Optional[str] = None,
    ) -> SREActionReceipt:
        return self._execute_action(
            action="close",
            target_id=alert_id,
            incident_id=incident_id,
            payload={"alert_id": alert_id, "user": actor, "note": note},
            dedupe_key=dedupe_key,
            approval_id=approval_id,
        )


# ── 3. Datadog ───────────────────────────────────────────────────────────────────────────────

class DatadogAdapter(SREAdapterBase):
    """Datadog monitor webhook intake + event/downtime receipt actions."""

    provider = "datadog"

    def parse_webhook(self, payload: Mapping[str, Any]) -> NormalizedAlert:
        ext_id = str(payload.get("alert_id") or payload.get("id") or "dd-unknown")
        labels = _parse_tags(payload.get("tags"))
        service = str(labels.get("service") or payload.get("service") or "unknown-service")
        environment = str(labels.get("env") or labels.get("environment") or "production")
        transition = str(payload.get("alert_transition") or payload.get("alert_status") or "Triggered")
        title = str(payload.get("title") or payload.get("alert_title") or f"Datadog monitor {ext_id}")
        route = labels.get("route") or payload.get("route")
        err_sig = labels.get("error_signature") or payload.get("error_signature")
        priority = payload.get("priority") or payload.get("alert_type") or "high"
        fp = _canonical_hash({"provider": self.provider, "id": ext_id, "transition": transition})
        dedupe_key = f"alert:datadog:{ext_id}:{transition.lower()}"
        return NormalizedAlert(
            provider=self.provider,
            external_id=ext_id,
            dedupe_key=dedupe_key,
            title=title,
            service=service,
            environment=environment,
            severity=_normalize_severity(priority),
            status=_normalize_status(transition),
            route=str(route) if route else None,
            error_signature=str(err_sig) if err_sig else None,
            summary=str(payload.get("event_msg") or payload.get("body") or title),
            url=str(payload.get("link")) if payload.get("link") else None,
            labels=labels,
            occurred_at=str(payload.get("date") or _now_iso()),
            raw_fingerprint=fp[:16],
        )

    def post_event(
        self,
        *,
        monitor_id: str,
        title: str,
        text: str,
        tags: Optional[list[str]] = None,
        incident_id: Optional[str] = None,
        dedupe_key: Optional[str] = None,
        approval_id: Optional[str] = None,
    ) -> SREActionReceipt:
        return self._execute_action(
            action="event",
            target_id=monitor_id,
            incident_id=incident_id,
            payload={"monitor_id": monitor_id, "title": title, "text": text, "tags": list(tags or [])},
            dedupe_key=dedupe_key,
            approval_id=approval_id,
        )

    def create_downtime(
        self,
        *,
        monitor_id: str,
        scope: str,
        duration_minutes: int,
        reason: str,
        incident_id: Optional[str] = None,
        dedupe_key: Optional[str] = None,
        approval_id: Optional[str] = None,
    ) -> SREActionReceipt:
        return self._execute_action(
            action="downtime",
            target_id=monitor_id,
            incident_id=incident_id,
            payload={
                "monitor_id": monitor_id,
                "scope": scope,
                "duration_minutes": int(duration_minutes),
                "message": reason,
            },
            dedupe_key=dedupe_key,
            approval_id=approval_id,
        )


# ── 4. Grafana ───────────────────────────────────────────────────────────────────────────────

class GrafanaAdapter(SREAdapterBase):
    """Grafana alerting webhook intake + annotation receipt actions."""

    provider = "grafana"

    def parse_webhook(self, payload: Mapping[str, Any]) -> NormalizedAlert:
        alerts = payload.get("alerts")
        if isinstance(alerts, list) and alerts and isinstance(alerts[0], Mapping):
            first = alerts[0]
            labels = _parse_tags(first.get("labels"))
            annotations = first.get("annotations") if isinstance(first.get("annotations"), Mapping) else {}
            ext_id = str(first.get("fingerprint") or payload.get("groupKey") or "gf-unknown")
            status = _normalize_status(first.get("status") or payload.get("status") or "firing")
            title = str(
                annotations.get("summary")
                or labels.get("alertname")
                or payload.get("title")
                or f"Grafana alert {ext_id}"
            )
            summary = str(annotations.get("description") or annotations.get("summary") or title)
            url = first.get("dashboardURL") or first.get("generatorURL") or payload.get("externalURL")
            occurred_at = str(first.get("startsAt") or _now_iso())
        else:
            labels = _parse_tags(payload.get("tags") or payload.get("commonLabels"))
            ext_id = str(payload.get("ruleId") or payload.get("fingerprint") or "gf-unknown")
            status = _normalize_status(payload.get("state") or payload.get("status") or "firing")
            title = str(payload.get("ruleName") or payload.get("title") or f"Grafana alert {ext_id}")
            summary = str(payload.get("message") or title)
            url = payload.get("ruleUrl")
            occurred_at = _now_iso()

        service = str(labels.get("service") or labels.get("app") or "unknown-service")
        environment = str(labels.get("env") or labels.get("environment") or "production")
        route = labels.get("route")
        if route and labels.get("method") and not route.startswith(labels["method"]):
            route = f"{labels['method']} {route}"
        err_sig = labels.get("error_signature")
        severity = labels.get("severity") or "high"
        fp = _canonical_hash({"provider": self.provider, "id": ext_id, "status": status})
        dedupe_key = f"alert:grafana:{ext_id}:{status}"
        return NormalizedAlert(
            provider=self.provider,
            external_id=ext_id,
            dedupe_key=dedupe_key,
            title=title,
            service=service,
            environment=environment,
            severity=_normalize_severity(severity),
            status=status,
            route=route,
            error_signature=err_sig,
            summary=summary,
            url=str(url) if url else None,
            labels=labels,
            occurred_at=occurred_at,
            raw_fingerprint=fp[:16],
        )

    def create_annotation(
        self,
        *,
        dashboard_uid: str,
        text: str,
        tags: Optional[list[str]] = None,
        incident_id: Optional[str] = None,
        dedupe_key: Optional[str] = None,
        approval_id: Optional[str] = None,
    ) -> SREActionReceipt:
        return self._execute_action(
            action="annotation",
            target_id=dashboard_uid,
            incident_id=incident_id,
            payload={"dashboard_uid": dashboard_uid, "text": text, "tags": list(tags or [])},
            dedupe_key=dedupe_key,
            approval_id=approval_id,
        )


# ── 5. Sentry ────────────────────────────────────────────────────────────────────────────────

class SentryAdapter(SREAdapterBase):
    """Sentry issue/error webhook intake + resolve/comment receipt actions."""

    provider = "sentry"

    def parse_webhook(self, payload: Mapping[str, Any]) -> NormalizedAlert:
        action = str(payload.get("action") or "triggered")
        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else payload
        issue = data.get("issue") if isinstance(data.get("issue"), Mapping) else {}
        event = data.get("event") if isinstance(data.get("event"), Mapping) else {}

        ext_id = str(issue.get("id") or event.get("issue_id") or event.get("event_id") or "sentry-unknown")
        project_obj = issue.get("project") if isinstance(issue.get("project"), Mapping) else {}
        service = str(
            project_obj.get("slug")
            or project_obj.get("name")
            or payload.get("project_slug")
            or event.get("project")
            or "unknown-service"
        )
        labels = _parse_tags(event.get("tags") or issue.get("tags"))
        environment = str(event.get("environment") or labels.get("environment") or labels.get("env") or "production")
        metadata = issue.get("metadata") if isinstance(issue.get("metadata"), Mapping) else {}
        exc_type = str(metadata.get("type") or "")
        culprit = str(issue.get("culprit") or event.get("culprit") or "")
        title = str(issue.get("title") or event.get("title") or f"Sentry issue {ext_id}")
        route = labels.get("transaction") or event.get("transaction") or labels.get("route")
        err_sig = f"{exc_type}: {culprit}".strip(": ") if (exc_type or culprit) else title
        level = issue.get("level") or event.get("level") or "error"
        status = _normalize_status(issue.get("status") or action)
        fp = _canonical_hash({"provider": self.provider, "id": ext_id, "action": action})
        dedupe_key = f"alert:sentry:{ext_id}:{action.lower()}"
        return NormalizedAlert(
            provider=self.provider,
            external_id=ext_id,
            dedupe_key=dedupe_key,
            title=title,
            service=service,
            environment=environment,
            severity=_normalize_severity(level),
            status=status,
            route=str(route) if route else None,
            error_signature=err_sig,
            summary=str(metadata.get("value") or title),
            url=str(issue.get("permalink") or event.get("web_url")) if (issue.get("permalink") or event.get("web_url")) else None,
            labels=labels,
            occurred_at=str(issue.get("lastSeen") or event.get("datetime") or _now_iso()),
            raw_fingerprint=fp[:16],
        )

    def resolve_issue(
        self,
        *,
        issue_id: str,
        actor: str,
        in_release: Optional[str] = None,
        incident_id: Optional[str] = None,
        dedupe_key: Optional[str] = None,
        approval_id: Optional[str] = None,
    ) -> SREActionReceipt:
        return self._execute_action(
            action="resolve",
            target_id=issue_id,
            incident_id=incident_id,
            payload={"issue_id": issue_id, "status": "resolved", "actor": actor, "in_release": in_release},
            dedupe_key=dedupe_key,
            approval_id=approval_id,
        )

    def add_comment(
        self,
        *,
        issue_id: str,
        actor: str,
        text: str,
        incident_id: Optional[str] = None,
        dedupe_key: Optional[str] = None,
        approval_id: Optional[str] = None,
    ) -> SREActionReceipt:
        return self._execute_action(
            action="comment",
            target_id=issue_id,
            incident_id=incident_id,
            payload={"issue_id": issue_id, "actor": actor, "text": text},
            dedupe_key=dedupe_key,
            approval_id=approval_id,
        )


# ── Registry helpers ─────────────────────────────────────────────────────────────────────────

_ADAPTER_CLASSES: dict[str, type[SREAdapterBase]] = {
    "pagerduty": PagerDutyAdapter,
    "opsgenie": OpsgenieAdapter,
    "datadog": DatadogAdapter,
    "grafana": GrafanaAdapter,
    "sentry": SentryAdapter,
}


class SREAdapterRegistry:
    """Policy-guarded registry holding all 5 SRE alert/observability adapters."""

    def __init__(
        self,
        *,
        policy: Optional[AdapterPolicy] = None,
        receipts: Optional[ReceiptLedger] = None,
        transport: Optional[SRETransport] = None,
    ) -> None:
        self.policy = policy or AdapterPolicy()
        self.receipts = receipts if receipts is not None else ReceiptLedger()
        self.transport: SRETransport = transport if transport is not None else DryRunSRETransport()
        self._adapters: dict[str, SREAdapterBase] = {
            name: cls(policy=self.policy, receipts=self.receipts, transport=self.transport)
            for name, cls in _ADAPTER_CLASSES.items()
        }

    def get(self, provider: str) -> SREAdapterBase:
        key = str(provider or "").strip().lower()
        if key not in self._adapters:
            raise ValueError(f"Unsupported SRE provider '{provider}'. Supported: {sorted(_ADAPTER_CLASSES)}")
        if key not in self.policy.allowed_providers:
            raise PolicyViolationError(f"SRE provider '{key}' is not permitted by adapter policy")
        return self._adapters[key]

    def parse_webhook(self, provider: str, payload: Mapping[str, Any]) -> NormalizedAlert:
        return self.get(provider).parse_webhook(payload)


def get_sre_adapter(
    provider: str,
    *,
    policy: Optional[AdapterPolicy] = None,
    receipts: Optional[ReceiptLedger] = None,
    transport: Optional[SRETransport] = None,
) -> SREAdapterBase:
    key = str(provider or "").strip().lower()
    cls = _ADAPTER_CLASSES.get(key)
    if cls is None:
        raise ValueError(f"Unsupported SRE provider '{provider}'. Supported: {sorted(_ADAPTER_CLASSES)}")
    pol = policy or AdapterPolicy()
    if key not in pol.allowed_providers:
        raise PolicyViolationError(f"SRE provider '{key}' is not permitted by adapter policy")
    return cls(policy=pol, receipts=receipts, transport=transport)


def parse_sre_webhook(
    provider: str,
    payload: Mapping[str, Any],
    *,
    policy: Optional[AdapterPolicy] = None,
) -> NormalizedAlert:
    return get_sre_adapter(provider, policy=policy).parse_webhook(payload)


__all__ = [
    "AdapterPolicy",
    "DEFAULT_ALLOWED_ACTIONS",
    "DatadogAdapter",
    "DryRunSRETransport",
    "GrafanaAdapter",
    "NormalizedAlert",
    "OpsgenieAdapter",
    "PagerDutyAdapter",
    "PolicyViolationError",
    "ReceiptLedger",
    "SREActionReceipt",
    "SREAdapterBase",
    "SREAdapterRegistry",
    "SRETransport",
    "SUPPORTED_PROVIDERS",
    "SentryAdapter",
    "get_sre_adapter",
    "parse_sre_webhook",
]
