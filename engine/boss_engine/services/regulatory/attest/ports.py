"""Narrow ports onto BOSS's notification, audit, approval and Vigil-task facilities.

The service never imports those facilities; adapters (`adapters.py`) bind them, and tests use
the in-memory ones.
"""
from __future__ import annotations

from typing import Any, Mapping, Protocol


class Notifier(Protocol):
    def notify(self, *, recipient: str, subject: str, body: str, dedupe_key: str,
               urgency: str = "normal") -> bool:
        """Queue one message. Idempotent on `dedupe_key`; returns True if newly queued."""


class AuditSink(Protocol):
    def record(self, event_type: str, *, actor: str, target_type: str, target_id: str,
               details: Mapping[str, Any]) -> None: ...


class TaskSink(Protocol):
    def open_task(self, *, key: str, title: str, assignee: str,
                  details: Mapping[str, Any]) -> str:
        """Open a follow-up task (Vigil tasks facility). Idempotent on `key`; returns its id."""


class ApprovalSink(Protocol):
    def request(self, *, key: str, subject: str, approver_role: str,
                details: Mapping[str, Any]) -> str:
        """Ask the approvals facility for a decision. Idempotent on `key`; returns its id."""
