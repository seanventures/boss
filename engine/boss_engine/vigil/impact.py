"""Customer impact: tickets that match a problem (DESIGN §7 step 8). The interface S5 fills in.

A match is a ticket opened in the problem's window plus ``FOLLOW_S`` (24 h) that shares a
service, component or region with the problem, or carries the error signature. S5 implements
``match`` through the tickets connectors (``connectors/tickets/*``: Jira, Linear, GitHub Issues,
Azure DevOps, Plane), keeping only ticket keys and titles (never bodies) in ``impact.json``.

Until then ``match`` is a pass-through: no tickets, said as such in the report.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, Optional, Sequence

FOLLOW_S = 24 * 3600

#: S5 sets this to its matcher: (problems, period) -> {"tickets": [...], "by_problem": {...}}.
MATCHER: Optional[Callable[[Sequence[Mapping[str, Any]], tuple[int, int]], dict]] = None


def match(problems: Sequence[Mapping[str, Any]], period: tuple[int, int]) -> dict[str, Any]:
    if MATCHER is not None:
        return MATCHER(problems, period)
    return {"tickets": [], "by_problem": {}, "matched": 0,
            "note": "ticket matching is not connected yet"}
