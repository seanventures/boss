"""The business clock. Every rule takes its time from here, never from `datetime.now()` in
the rule itself, so SLA and deadline behaviour is testable to the second.

In the sandbox (mock connectors) the clock is pinned to the synthetic world — the mocks' data
starts 2025-01-01, so a wall-clock date would put every transaction outside every chargeback
window — and an admin can move it forward (`POST /api/v1/sandbox/clock`) to walk deadlines
and SLA breaches. With real connectors it is the wall clock and cannot be moved.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .sla import iso, parse_ts

#: The sandbox's first business day: after the synthetic transactions (Jan-Mar 2025), inside
#: their chargeback windows.
SANDBOX_START = "2025-04-07T09:00:00Z"


def now(tx: Any, sandbox: bool) -> datetime:
    if not sandbox:
        return datetime.now(timezone.utc)
    doc = tx.get("setting", "clock")
    return parse_ts(doc["now"] if doc else SANDBOX_START)


def set_now(tx: Any, value: str) -> str:
    target = parse_ts(value)
    doc = tx.get("setting", "clock") or {"id": "clock"}
    if doc.get("now") and target < parse_ts(doc["now"]):
        from .domain import DisputeError

        raise DisputeError("the sandbox clock only moves forward", code="clock_backwards",
                           status=409)
    doc["now"] = iso(target)
    tx.put("setting", doc)
    return doc["now"]
