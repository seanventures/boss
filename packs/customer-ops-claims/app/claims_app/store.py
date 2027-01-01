"""Storage for the claims app: one small interface, two implementations.

* :class:`MemoryStore` — in-process, for unit tests and the scripted acceptance run.
* :class:`claims_app.pg_store.PostgresStore` — the app's Postgres (`DATABASE_URL`, the app
  runtime contract). The API is stateless: every fact, timer and counter lives in the DB, so N
  workers can serve the same claims.

Records are grouped by kind (one table per kind in Postgres): ``claim``, ``document``,
``reserve``, ``payout``, ``approval``, ``note``, ``staff``, ``outbox``, ``setting``. Each has an ``id``, an
optional ``claim_id`` and a JSON body. The audit trail is separate: append-only and
hash-chained (each event's ``hash`` covers its body and the previous event's ``hash``), so an
edited or deleted event breaks the chain and :func:`verify_chain` says where."""
from __future__ import annotations

import copy
import hashlib
import json
import threading
from contextlib import contextmanager
from typing import Any, Iterator, Optional, Protocol

KINDS = ("claim", "document", "reserve", "payout", "approval", "note", "staff", "outbox",
         "setting")
GENESIS = "0" * 64


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def chain_hash(prev_hash: str, body: dict[str, Any]) -> str:
    return hashlib.sha256((prev_hash + canonical(body)).encode("utf-8")).hexdigest()


def verify_chain(events: list[dict[str, Any]]) -> tuple[bool, Optional[int]]:
    """(ok, first_bad_seq). Events in seq order, each with prev_hash, hash and its body."""
    prev = GENESIS
    for event in events:
        body = {k: v for k, v in event.items() if k not in ("hash", "prev_hash", "seq")}
        if event["prev_hash"] != prev or chain_hash(prev, body) != event["hash"]:
            return False, event["seq"]
        prev = event["hash"]
    return True, None


class Store(Protocol):
    def transaction(self): ...
    def put(self, kind: str, record: dict[str, Any]) -> dict[str, Any]: ...
    def get(self, kind: str, record_id: str) -> Optional[dict[str, Any]]: ...
    def list(self, kind: str, claim_id: Optional[str] = None,
             **equals: Any) -> list[dict[str, Any]]: ...
    def put_blob(self, blob_id: str, content: bytes) -> None: ...
    def get_blob(self, blob_id: str) -> Optional[bytes]: ...
    def next_value(self, sequence: str) -> int: ...
    def append_audit(self, body: dict[str, Any]) -> dict[str, Any]: ...
    def audit(self, claim_id: Optional[str] = None) -> list[dict[str, Any]]: ...


class MemoryStore:
    """Everything in dicts, one lock. Same semantics as Postgres: copies in, copies out."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._records: dict[str, dict[str, dict[str, Any]]] = {k: {} for k in KINDS}
        self._blobs: dict[str, bytes] = {}
        self._sequences: dict[str, int] = {}
        self._audit: list[dict[str, Any]] = []

    @contextmanager
    def transaction(self) -> Iterator["MemoryStore"]:
        with self._lock:
            snapshot = (copy.deepcopy(self._records), dict(self._blobs),
                        dict(self._sequences), list(self._audit))
            try:
                yield self
            except BaseException:
                self._records, self._blobs, self._sequences, self._audit = snapshot
                raise

    def put(self, kind: str, record: dict[str, Any]) -> dict[str, Any]:
        assert kind in KINDS, kind
        with self._lock:
            self._records[kind][record["id"]] = copy.deepcopy(record)
        return copy.deepcopy(record)

    def get(self, kind: str, record_id: str) -> Optional[dict[str, Any]]:
        found = self._records[kind].get(record_id)
        return copy.deepcopy(found) if found is not None else None

    def list(self, kind: str, claim_id: Optional[str] = None, **equals: Any) -> list[dict]:
        rows = [r for r in self._records[kind].values()
                if (claim_id is None or r.get("claim_id") == claim_id)
                and all(r.get(k) == v for k, v in equals.items())]
        return copy.deepcopy(sorted(rows, key=lambda r: (r.get("created_at") or "", r["id"])))

    def put_blob(self, blob_id: str, content: bytes) -> None:
        self._blobs[blob_id] = bytes(content)

    def get_blob(self, blob_id: str) -> Optional[bytes]:
        return self._blobs.get(blob_id)

    def next_value(self, sequence: str) -> int:
        with self._lock:
            self._sequences[sequence] = self._sequences.get(sequence, 0) + 1
            return self._sequences[sequence]

    def append_audit(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            prev = self._audit[-1]["hash"] if self._audit else GENESIS
            event = {**copy.deepcopy(body), "seq": len(self._audit) + 1, "prev_hash": prev,
                     "hash": chain_hash(prev, body)}
            self._audit.append(event)
            return copy.deepcopy(event)

    def audit(self, claim_id: Optional[str] = None) -> list[dict[str, Any]]:
        rows = [e for e in self._audit if claim_id is None or e.get("claim_id") == claim_id]
        return copy.deepcopy(rows)

    # test hook: what an attacker editing the table would do
    def _tamper_audit(self, seq: int, **changes: Any) -> None:
        self._audit[seq - 1].update(changes)
