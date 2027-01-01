"""Name screening of a case's parties against the Phase 1 sanctions/PEP mock, with scored hits
and an analyst's audited disposition of each (SPEC §6.1, AT-13, AT-14).

The flow:

1. **Request.** A person (investigator, analyst or MLRO) screens the case's subject customers,
   and optionally the linked parties out to ``linked_party_depth`` in the linked-entities graph
   (overlay ``screening.linked_party_depth``, 0-2, default 1). The lists are the overlay's
   ``screening.lists``. ``screening.requested`` is audited with the subjects, the lists and the
   provider response hash.
2. **Score.** The provider is the ``mock_screening`` pack connector (the adapter interface is
   :class:`ScreeningProvider`: ``screen(name) -> matches``; a real vendor is a governed build).
   Its 0..1 score is reported as 0..100. A score of ``min_score`` (default 80) or more is a
   **hit**; ``weak_floor`` (60) to ``min_score - 1`` is a **weak** hit, collapsed in the UI but
   still stored and still dispositioned; anything lower is dropped.
3. **Disposition.** Each hit is ``true_match``, ``possible`` or ``false_match``, always with a
   reason, by a person; ``screening.hit_dispositioned`` is audited with before/after. An agent
   identity is refused (403, ``auth.denied``).
4. **Re-screen.** A new request supersedes the old hits; a disposition carries over when the
   provider record id and the subject are the same (SPEC §6.1.5), and says where it came from.
5. **Guards for the decision flow** (case-core's ``propose`` calls :meth:`proposal_guard`):
   every current hit must be dispositioned ("2 screening hits need a disposition"), and a
   ``true_match`` on sanctions leaves only SAR / STR / exit as outcomes (escalating stays open) and notifies the
   MLRO at once.

A list the provider does not offer (the mock has no adverse-media list) is recorded as
``lists_not_covered`` on the request, never silently treated as "no hits".
"""
from __future__ import annotations

import uuid
from typing import Any, Callable, Iterable, Mapping, Optional, Protocol

from .common import Actor, AuditSink, Refused, require_human, require_reader, utcnow
from .facts import CaseFacts, case_or_404
from .graph import build_graph
from .store import InvestigatorStore, canonical_sha256

DISPOSITIONS = ("true_match", "possible", "false_match")
ALL_LISTS = ("sanctions", "pep", "adverse_media")
#: The mock's list names -> the pack's list keys.
PROVIDER_LISTS = {"SANCTIONS-EX": "sanctions", "PEP-EX": "pep"}
#: Outcomes still open once a sanctions true match is on the case (SPEC §6.1.4). Escalating
#: to the MLRO is a transition, not an outcome, and stays open; case-core's
#: ``statemachine.SANCTIONS_ALLOWED_OUTCOMES`` holds the same three.
SANCTIONS_ALLOWED_OUTCOMES = ("sar_filed", "str_filed", "exit_relationship")
MAX_LINKED_DEPTH = 2


class ScreeningProvider(Protocol):
    key: str
    lists: tuple

    def screen(self, name: str, *, floor: float) -> list[dict[str, Any]]: ...


class MockScreeningProvider:
    """The Phase 1 ``mock_screening`` connector behind the adapter interface."""

    key = "mock_screening"
    lists = ("sanctions", "pep")

    def __init__(self, seed: int = 42, connector: Any = None):
        if connector is None:
            from boss_engine.connectors.packs import create_connector

            connector = create_connector("mock_screening", {}, seed=seed)
        self.connector = connector

    def screen(self, name: str, *, floor: float) -> list[dict[str, Any]]:
        return list(self.connector.call("screen_name", name=name, threshold=floor))


def _settings(config: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    cfg = dict(config or {})
    min_score = int(cfg.get("min_score", 80))
    weak_floor = int(cfg.get("weak_floor", 60))
    depth = int(cfg.get("linked_party_depth", 1))
    lists = tuple(cfg.get("lists") or ALL_LISTS)
    if not 0 < weak_floor <= min_score <= 100:
        raise ValueError("screening: 0 < weak_floor <= min_score <= 100")
    if not 0 <= depth <= MAX_LINKED_DEPTH:
        raise ValueError(f"screening.linked_party_depth is 0-{MAX_LINKED_DEPTH}")
    unknown = [x for x in lists if x not in ALL_LISTS]
    if unknown:
        raise ValueError(f"screening.lists: unknown list(s) {', '.join(unknown)}")
    return {"min_score": min_score, "weak_floor": weak_floor, "linked_party_depth": depth,
            "lists": lists}


class ScreeningService:
    def __init__(self, facts: CaseFacts, store: InvestigatorStore, audit: AuditSink,
                 provider: Optional[ScreeningProvider] = None, *,
                 config: Optional[Mapping[str, Any]] = None,
                 notify: Optional[Callable[[str, Mapping[str, Any]], None]] = None):
        self.facts = facts
        self.store = store
        self.audit = audit
        self.provider = provider or MockScreeningProvider()
        self.config = _settings(config)
        #: ``notify(recipient_role, payload)`` — in-app/email fan-out is case-core's (G13).
        self.notify = notify or (lambda _role, _payload: None)

    # -- subjects ------------------------------------------------------------------------------
    def subjects(self, case_id: str, *, include_linked: bool = True,
                 depth: Optional[int] = None) -> list[dict[str, Any]]:
        case = case_or_404(self.facts, case_id)
        want = self.config["linked_party_depth"] if depth is None else int(depth)
        if not 0 <= want <= MAX_LINKED_DEPTH:
            raise Refused(f"linked-party depth is 0-{MAX_LINKED_DEPTH}", 422, code="bad_depth")
        out: list[dict[str, Any]] = []
        for cid in case.subject_customer_ids:
            c = self.facts.customer(cid)
            if c:
                out.append({"kind": "customer", "id": cid, "name": c.display_name, "depth": 0})
        if include_linked and want > 0:
            g = build_graph(self.facts, case.subject_customer_ids, depth=want, max_nodes=500,
                            case_id=case_id)
            for n in g["nodes"]:
                if n["depth"] == 0 or n["kind"] == "account":
                    continue
                kind, _, ident = n["id"].partition(":")
                out.append({"kind": kind, "id": ident, "name": n["label"], "depth": n["depth"]})
        seen, unique = set(), []
        for s in out:
            if (s["kind"], s["id"]) not in seen:
                seen.add((s["kind"], s["id"]))
                unique.append(s)
        return unique

    # -- request -------------------------------------------------------------------------------
    def screen_case(self, case_id: str, *, actor: Actor, include_linked: bool = True,
                    depth: Optional[int] = None,
                    lists: Optional[Iterable[str]] = None) -> dict[str, Any]:
        require_human(actor, self.audit, action="screening.request", object_type="case",
                      object_id=case_id)
        wanted = tuple(lists or self.config["lists"])
        bad = [x for x in wanted if x not in ALL_LISTS]
        if bad:
            raise Refused(f"unknown list(s): {', '.join(bad)}", 422, code="bad_lists")
        subjects = self.subjects(case_id, include_linked=include_linked, depth=depth)
        floor = self.config["weak_floor"] / 100.0
        request_id = f"scr_{uuid.uuid4().hex[:12]}"
        raw: list[dict[str, Any]] = []
        hits: list[dict[str, Any]] = []
        previous = {(h["subject_kind"], h["subject_id"], h["provider_record_id"]): h
                    for h in self.store.hits(case_id)}
        for subject in subjects:
            matches = self.provider.screen(subject["name"], floor=floor)
            raw.append({"subject": subject, "matches": matches})
            for m in matches:
                list_key = PROVIDER_LISTS.get(str(m.get("list")), "")
                if list_key not in wanted:
                    continue
                score = int(round(float(m["score"]) * 100))
                if score < self.config["weak_floor"]:
                    continue
                strength = "hit" if score >= self.config["min_score"] else "weak"
                prior = previous.get((subject["kind"], subject["id"], str(m["entry_id"])))
                carried = prior is not None and prior["disposition"] != "unreviewed"
                hits.append({
                    "hit_id": f"hit_{uuid.uuid4().hex[:12]}",
                    "request_id": request_id, "case_id": case_id,
                    "subject_kind": subject["kind"], "subject_id": subject["id"],
                    "subject_name": subject["name"], "list_name": list_key,
                    "provider_list": str(m.get("list")),
                    "provider_record_id": str(m["entry_id"]),
                    "matched_name": str(m["matched_name"]), "match_score": score,
                    "strength": strength,
                    "match_fields": ["name"],
                    "provider_record": {k: m.get(k) for k in ("entry_id", "matched_name", "list",
                                                             "kind", "country", "score")},
                    "disposition": prior["disposition"] if carried else "unreviewed",
                    "disposition_reason": prior["disposition_reason"] if carried else None,
                    "dispositioned_by": prior["dispositioned_by"] if carried else None,
                    "dispositioned_at": prior["dispositioned_at"] if carried else None,
                    "carried_from_hit_id": prior["hit_id"] if carried else None,
                    "superseded": 0,
                })
        covered = [x for x in wanted if x in self.provider.lists]
        not_covered = [x for x in wanted if x not in self.provider.lists]
        response_hash = canonical_sha256(raw)
        self.store.supersede_hits(case_id)
        self.store.add_request({
            "request_id": request_id, "case_id": case_id,
            "subjects": subjects, "lists": list(covered) + list(not_covered),
            "lists_not_covered": not_covered, "provider": self.provider.key,
            "response_sha256": response_hash, "requested_by": actor.label,
        }, hits)
        self.audit.emit(actor=actor, action="screening.requested", object_type="case",
                        object_id=case_id, after={
                            "request_id": request_id, "subjects": len(subjects),
                            "lists": list(wanted), "lists_not_covered": not_covered,
                            "provider": self.provider.key, "response_sha256": response_hash,
                            "hits": sum(1 for h in hits if h["strength"] == "hit"),
                            "weak": sum(1 for h in hits if h["strength"] == "weak"),
                            "carried_over": sum(1 for h in hits if h["carried_from_hit_id"])})
        self._notify_sanctions(case_id, [h for h in hits if h["disposition"] == "true_match"
                                         and h["list_name"] == "sanctions"])
        return self.view(case_id, actor=actor)

    # -- disposition ---------------------------------------------------------------------------
    def disposition(self, hit_id: str, *, actor: Actor, disposition: str,
                    reason: str) -> dict[str, Any]:
        hit = self.store.hit(hit_id)
        if hit is None:
            raise Refused(f"no screening hit {hit_id}", 404, code="not_found")
        require_human(actor, self.audit, action="screening.disposition",
                      object_type="screening_hit", object_id=hit_id)
        if hit["superseded"]:
            raise Refused("this hit belongs to an earlier screening; disposition the current "
                          "one", 409, code="superseded")
        if disposition not in DISPOSITIONS:
            raise Refused(f"disposition is one of {', '.join(DISPOSITIONS)}", 422,
                          code="bad_disposition")
        reason = " ".join(str(reason or "").split())
        if len(reason) < 3:
            raise Refused("a disposition needs a reason", 422, code="reason_required")
        before = {"disposition": hit["disposition"], "reason": hit["disposition_reason"]}
        self.store.set_disposition(hit_id, disposition=disposition, disposition_reason=reason,
                                   dispositioned_by=actor.label, dispositioned_at=utcnow(),
                                   carried_from_hit_id=None)
        self.audit.emit(actor=actor, action="screening.hit_dispositioned",
                        object_type="screening_hit", object_id=hit_id, before=before,
                        after={"disposition": disposition, "case_id": hit["case_id"],
                               "list": hit["list_name"], "score": hit["match_score"]},
                        reason=reason)
        updated = self.store.hit(hit_id) or {}
        if disposition == "true_match" and hit["list_name"] == "sanctions":
            self._notify_sanctions(hit["case_id"], [updated])
        return _public_hit(updated)

    def _notify_sanctions(self, case_id: str, hits: list[Mapping[str, Any]]) -> None:
        for h in hits:
            # Links only: never PII or SAR content in a notification (SPEC §10).
            self.notify("mlro", {"kind": "screening.sanctions_true_match", "case_id": case_id,
                                 "hit_id": h["hit_id"]})

    # -- reads and the decision guard -----------------------------------------------------------
    def view(self, case_id: str, *, actor: Actor) -> dict[str, Any]:
        require_reader(actor, self.audit, object_type="case", object_id=case_id)
        case_or_404(self.facts, case_id)
        requests = self.store.requests(case_id)
        # Best first; ties in a stable order (never the random hit id's).
        hits = [_public_hit(h) for h in sorted(
            self.store.hits(case_id), key=lambda h: (-h["match_score"], h["subject_kind"],
                                                     h["subject_id"], h["provider_record_id"]))]
        latest = requests[-1] if requests else None
        return {
            "case_id": case_id,
            "request": ({k: latest[k] for k in ("request_id", "subjects", "lists",
                                               "lists_not_covered", "provider",
                                               "response_sha256", "requested_by")}
                        | {"requested_at": str(latest["created_at"])}) if latest else None,
            "requests": len(requests),
            "hits": [h for h in hits if h["strength"] == "hit"],
            "weak_hits": [h for h in hits if h["strength"] == "weak"],
            "guard": self.proposal_guard(case_id),
            "config": dict(self.config),
        }

    def proposal_guard(self, case_id: str) -> dict[str, Any]:
        """What the screening says about proposing a decision (case-core's ``propose`` reads
        this; SPEC §4.2 guard, AT-13, AT-14)."""
        hits = self.store.hits(case_id)
        unreviewed = [h["hit_id"] for h in hits if h["disposition"] == "unreviewed"]
        sanctions = [h["hit_id"] for h in hits
                     if h["disposition"] == "true_match" and h["list_name"] == "sanctions"]
        blockers = []
        if unreviewed:
            n = len(unreviewed)
            blockers.append(f"{n} screening hit{'s' if n != 1 else ''} "
                            f"need{'s' if n == 1 else ''} a disposition")
        return {
            "screened": bool(self.store.requests(case_id)),
            "unreviewed_hit_ids": unreviewed,
            "sanctions_true_match_hit_ids": sanctions,
            "allowed_outcomes": list(SANCTIONS_ALLOWED_OUTCOMES) if sanctions else None,
            "blockers": blockers,
            "can_propose": not blockers,
        }


def _public_hit(h: Mapping[str, Any]) -> dict[str, Any]:
    out = {k: h.get(k) for k in (
        "hit_id", "request_id", "case_id", "subject_kind", "subject_id", "subject_name",
        "list_name", "provider_record_id", "matched_name", "match_score", "strength",
        "match_fields", "provider_record", "disposition", "disposition_reason",
        "dispositioned_by", "carried_from_hit_id")}
    out["dispositioned_at"] = str(h["dispositioned_at"]) if h.get("dispositioned_at") else None
    return out


__all__ = ["ALL_LISTS", "DISPOSITIONS", "MockScreeningProvider", "SANCTIONS_ALLOWED_OUTCOMES",
           "ScreeningProvider", "ScreeningService"]
