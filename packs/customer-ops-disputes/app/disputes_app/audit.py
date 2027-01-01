"""The audit trail: append-only and hash-chained.

Every write the app makes appends one event. Each event's `hash` is SHA-256 over its own
canonical content plus the previous event's hash, so an edited, removed or reordered event
breaks the chain and `verify_chain` names the first one that does. The store only appends;
there is no update or delete path for audit rows.

An event records who (actor id, kind, roles), what (action, from and to state, detail) and
when (the business clock). Detail never holds attachment content or an access code.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Optional

GENESIS = "0" * 64

_HASHED = ("seq", "at", "actor_id", "actor_kind", "actor_roles", "action", "dispute_id",
           "from_state", "to_state", "detail", "prev_hash")


def event_hash(event: dict[str, Any]) -> str:
    body = {k: event.get(k) for k in _HASHED}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def seal(event: dict[str, Any], *, seq: int, prev_hash: Optional[str]) -> dict[str, Any]:
    event = dict(event, seq=seq, prev_hash=prev_hash or GENESIS)
    event["hash"] = event_hash(event)
    return event


def verify_chain(events: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """{ok, count, broken_at, reason}: walks the chain in sequence order."""
    prev, count = GENESIS, 0
    for event in sorted(events, key=lambda e: e["seq"]):
        count += 1
        if event.get("prev_hash") != prev:
            return {"ok": False, "count": count, "broken_at": event["seq"],
                    "reason": "the previous-hash link does not match (an event was removed "
                              "or reordered)"}
        if event_hash(event) != event.get("hash"):
            return {"ok": False, "count": count, "broken_at": event["seq"],
                    "reason": "the event's content does not match its hash (it was edited)"}
        prev = event["hash"]
    return {"ok": True, "count": count, "broken_at": None, "reason": ""}
