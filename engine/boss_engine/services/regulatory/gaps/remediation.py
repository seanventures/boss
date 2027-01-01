"""Remediation: a gap becomes a governed BOSS build request, and the link is recorded.

`remediate_gap(gap, starter=...)` never starts a build itself. It classifies the risk tier,
asks the injected `starter` (production: a task through the normal intake path, see
`TaskIntakeStarter`) and records gap -> build -> PR/evidence -> obligation in a `GapStore`.
Repeating the call for the same gap returns the same link (no second build).
"""
from __future__ import annotations

import re
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional, Protocol

CONFIG, CODE = "config", "code"
HIGH_RISK_WORDS = re.compile(
    r"\b(auth\w*|login|sso|session|approv\w*|payment\w*|payout|credential\w*|permission\w*|"
    r"secret\w*|identity)\b", re.I)


class BuildStarter(Protocol):
    """Start a governed build; return at least {"build_id": str} (and "task_id" if different)."""
    def __call__(self, request: dict[str, Any]) -> Mapping[str, Any]: ...


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def classify(gap: Mapping[str, Any], change_kind: Optional[str] = None,
             paths: Optional[list[str]] = None) -> dict[str, Any]:
    """Risk tier for the build request. Tier 3 = touches auth/approvals/payments (two people at
    the merge); config-only = tier 2 with the config pipeline; code = tier 2 with normal gates
    (the engine raises it to 3 itself when the plan changes a declared sensitive path)."""
    kind = change_kind or (CODE if gap.get("code_links") else CONFIG)
    if kind not in (CONFIG, CODE):
        raise ValueError("change_kind must be 'config' or 'code'")
    haystack = " ".join([gap.get("obligation_title", ""), *(paths or []),
                         *gap.get("code_links", [])])
    hit = HIGH_RISK_WORDS.search(haystack)
    if hit:
        return {"change_kind": kind, "risk_tier": 3, "gates": "high_risk",
                "reason": f"touches {hit.group(0).lower()}: high risk, a person signs the plan"}
    if kind == CONFIG:
        return {"change_kind": kind, "risk_tier": 2, "gates": "config_only",
                "reason": "config-only change: tier 2"}
    return {"change_kind": kind, "risk_tier": 2, "gates": "standard",
            "reason": "code change: tier 2 with the normal gates"}


class GapStore:
    """In-memory, per-process, thread-safe. Gaps, gap->build links and obligation evidence."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.gaps: dict[str, dict[str, Any]] = {}
        self.links: dict[str, dict[str, Any]] = {}          # gap id -> link
        self.evidence: dict[str, list[dict[str, Any]]] = {}  # obligation id -> evidence rows

    def put_gaps(self, gaps: list[Mapping[str, Any]]) -> None:
        with self._lock:
            for g in gaps:
                old = self.gaps.get(g["id"])
                self.gaps[g["id"]] = {**g, "status": old["status"]} if old else dict(g)

    def list(self, kind: Optional[str] = None, severity: Optional[str] = None,
             status: Optional[str] = None) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(g) for g in self.gaps.values()
                    if (not kind or g["kind"] == kind.upper())
                    and (not severity or g["severity"] == severity.lower())
                    and (not status or g["status"] == status)]

    def get(self, gap_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            g = self.gaps.get(gap_id)
            return dict(g, link=self.links.get(gap_id)) if g else None


def remediate_gap(gap: Mapping[str, Any], *, starter: BuildStarter, store: GapStore,
                  actor: str = "system", change_kind: Optional[str] = None,
                  paths: Optional[list[str]] = None) -> dict[str, Any]:
    with store._lock:
        existing = store.links.get(gap["id"])
        if existing:
            return existing
        risk = classify(gap, change_kind, paths)
        request = {
            "title": f"Remediate {gap['kind'].lower()} gap for {gap['obligation_id']}",
            "description": (f"{gap['reason']}. Obligation {gap['obligation_id']}: "
                            f"{gap.get('obligation_title', '')}. Controls: "
                            f"{', '.join(gap.get('control_ids', [])) or 'none'}. "
                            f"Versions {gap.get('from_version')} -> {gap.get('to_version')}."),
            "dedupe_key": f"regulatory-gap:{gap['id']}",
            "risk_tier": risk["risk_tier"], "change_kind": risk["change_kind"],
            "gates": risk["gates"], "paths": list(paths or []),
            "source": {"gap_id": gap["id"], "obligation_id": gap["obligation_id"],
                       "gap_kind": gap["kind"]},
            "requested_by": actor,
        }
        started = dict(starter(request))
        build_id = started.get("build_id") or started.get("task_id")
        if not build_id:
            raise ValueError("build starter returned no build_id")
        link = {"gap_id": gap["id"], "obligation_id": gap["obligation_id"],
                "build_id": str(build_id), "task_id": started.get("task_id"),
                "risk_tier": risk["risk_tier"], "change_kind": risk["change_kind"],
                "risk_reason": risk["reason"], "status": "build_requested",
                "pr_url": None, "evidence": [], "requested_by": actor, "created_at": _now()}
        store.links[gap["id"]] = link
        if gap["id"] in store.gaps:
            store.gaps[gap["id"]]["status"] = "remediating"
        return link


def record_build_outcome(store: GapStore, build_id: str, *, status: str,
                         pr_url: Optional[str] = None,
                         evidence: Optional[list[Mapping[str, Any]]] = None) -> Optional[dict[str, Any]]:
    """Called when the build finishes: evidence flows back to the obligation. `status` is
    'completed' or 'failed'; only a completed build closes the gap."""
    if status not in ("completed", "failed"):
        raise ValueError("status must be 'completed' or 'failed'")
    with store._lock:
        link = next((x for x in store.links.values() if x["build_id"] == build_id), None)
        if link is None:
            return None
        link["status"] = status
        link["pr_url"] = pr_url or link["pr_url"]
        rows = [dict(e) for e in (evidence or [])]
        link["evidence"].extend(rows)
        if status == "completed":
            store.evidence.setdefault(link["obligation_id"], []).append(
                {"gap_id": link["gap_id"], "build_id": build_id, "pr_url": link["pr_url"],
                 "evidence": rows, "recorded_at": _now()})
            if link["gap_id"] in store.gaps:
                store.gaps[link["gap_id"]]["status"] = "resolved"
        elif link["gap_id"] in store.gaps:
            store.gaps[link["gap_id"]]["status"] = "open"
            del store.links[link["gap_id"]]   # a failed build may be requested again
            link["status"] = "failed"
        return link


def chain(store: GapStore, gap_id: str) -> Optional[dict[str, Any]]:
    """obligation -> gap -> build -> PR -> evidence, for the report."""
    g = store.get(gap_id)
    if not g:
        return None
    link = g.get("link")
    return {"obligation_id": g["obligation_id"], "gap_id": gap_id,
            "build_id": link["build_id"] if link else None,
            "pr_url": link["pr_url"] if link else None,
            "evidence": store.evidence.get(g["obligation_id"], [])}


class TaskIntakeStarter:
    """Production starter: a task through the same intake every governed build starts from.

    `begin_fn() -> context manager yielding a connection` and `intake` (CommandIntakeService)
    are injected by the API layer, so this module imports neither.
    """

    def __init__(self, *, intake: Any, begin_fn: Callable[[], Any], project_id: str) -> None:
        self.intake, self.begin_fn, self.project_id = intake, begin_fn, project_id

    def __call__(self, request: dict[str, Any]) -> dict[str, Any]:
        with self.begin_fn() as connection:
            res = self.intake.create_task(
                connection, project_id=self.project_id, title=request["title"][:200],
                description=request["description"], dedupe_key=request["dedupe_key"],
                priority="p1" if request["risk_tier"] >= 3 else "p2",
                risk_tier=request["risk_tier"],
                inputs={"change_kind": request["change_kind"], "gates": request["gates"],
                        "paths": request["paths"], "source": request["source"]})
        return {"task_id": res["task_id"], "build_id": res["task_id"]}
