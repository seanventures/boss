"""Bind the ports to BOSS's own facilities. Imports are lazy: the service core needs none."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping


class IdentityAuditSink:
    """AuditSink over the hash-chained identity audit (`identity.audit.record`)."""

    def __init__(self, db: Any, org_id: str) -> None:
        self.db, self.org_id = db, org_id

    def record(self, event_type: str, *, actor: str, target_type: str, target_id: str,
               details: Mapping[str, Any]) -> None:
        from boss_engine.identity import audit

        audit.record(audit.SecurityEvent(
            org_id=self.org_id, event_type=event_type, outcome=audit.Outcome.INFO,
            stream=audit.Stream.SECURITY, actor_principal_id=actor if actor.startswith("usr_") else None,
            target_type=target_type, target_id=target_id, details={"actor": actor, **dict(details)}),
            db=self.db)


class OutboxNotifier:
    """Notifier over the notifications outbox (`services.notify`): one row per message,
    idempotent on the dedupe key, delivered by the outbox worker with its retries."""

    def __init__(self, connection: Any, project_id: str, contact_point_id: str) -> None:
        self.connection, self.project_id, self.cp = connection, project_id, contact_point_id

    def notify(self, *, recipient: str, subject: str, body: str, dedupe_key: str,
               urgency: str = "normal") -> bool:
        from boss_engine.services import notify

        return notify._enqueue(  # the one enqueue path; it owns the dedupe insert
            self.connection, self.project_id, cp_id=self.cp, group_key=f"attest:{recipient}",
            kind="attestation", urgency=urgency, alert_ids=[], incident_id=None, subject=subject,
            body=body, dedupe=dedupe_key, now=datetime.now(timezone.utc),
            payload={"recipient": recipient})


class VigilTaskSink:
    """TaskSink over Vigil tasks: `create` is any callable that takes a task definition and
    returns its id (the API binds `vigil.tasks.create_task` with its connection and org)."""

    def __init__(self, create: Any) -> None:
        self._create, self._seen = create, {}

    def open_task(self, *, key: str, title: str, assignee: str,
                  details: Mapping[str, Any]) -> str:
        if key not in self._seen:
            self._seen[key] = self._create({"name": title[:120], "assignee": assignee,
                                            "key": key, "details": dict(details)})
        return self._seen[key]
