"""In-memory store and recording ports (tests, the synthetic data and the default API store)."""
from __future__ import annotations

from typing import Any, Mapping, Optional

from .models import Attestation


class InMemoryStore:
    def __init__(self) -> None:
        self._rows: list[Attestation] = []
        self.escalated: set[str] = set()

    def add(self, a: Attestation) -> None:
        self._rows.append(a)

    def get(self, attestation_id: str) -> Optional[Attestation]:
        return next((a for a in self._rows if a.id == attestation_id), None)

    def for_control(self, control_id: str) -> list[Attestation]:
        return [a for a in self._rows if a.control_id == control_id]

    def all(self) -> list[Attestation]:
        return list(self._rows)

    def mark_escalated(self, key: str) -> bool:
        """True the first time `key` is seen."""
        if key in self.escalated:
            return False
        self.escalated.add(key)
        return True


class RecordingPorts:
    """Implements Notifier, AuditSink, TaskSink and ApprovalSink by remembering the calls."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.tasks: list[dict[str, Any]] = []
        self.approvals: list[dict[str, Any]] = []
        self._seen: set[str] = set()

    def notify(self, *, recipient: str, subject: str, body: str, dedupe_key: str,
               urgency: str = "normal") -> bool:
        if dedupe_key in self._seen:
            return False
        self._seen.add(dedupe_key)
        self.messages.append({"recipient": recipient, "subject": subject, "body": body,
                              "dedupe_key": dedupe_key, "urgency": urgency})
        return True

    def record(self, event_type: str, *, actor: str, target_type: str, target_id: str,
               details: Mapping[str, Any]) -> None:
        self.events.append({"event_type": event_type, "actor": actor, "target_type": target_type,
                            "target_id": target_id, "details": dict(details)})

    def open_task(self, *, key: str, title: str, assignee: str,
                  details: Mapping[str, Any]) -> str:
        for t in self.tasks:
            if t["key"] == key:
                return t["id"]
        tid = f"task-{len(self.tasks) + 1}"
        self.tasks.append({"id": tid, "key": key, "title": title, "assignee": assignee,
                           "details": dict(details)})
        return tid

    def request(self, *, key: str, subject: str, approver_role: str,
                details: Mapping[str, Any]) -> str:
        for a in self.approvals:
            if a["key"] == key:
                return a["id"]
        aid = f"apr-{len(self.approvals) + 1}"
        self.approvals.append({"id": aid, "key": key, "subject": subject,
                               "approver_role": approver_role, "details": dict(details)})
        return aid
