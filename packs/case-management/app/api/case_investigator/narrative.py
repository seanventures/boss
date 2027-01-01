"""The AI investigator assistant's narrative draft (SPEC §2 J1.5, §6.2-§6.4).

A person asks for a draft; the SAR Narrator role agent drafts it from the case's evidence set
(transactions, KYC fields, graph edges, screening hits, notes) through the engine contract;
the server checks every citation (``citations.verify``) and stores the draft as a
``NarrativeVersion`` labelled "AI draft, not reviewed". A person then edits it (each edit a new
version, checked the same way) and accepts it. The draft, every edit and the acceptance are
audited: ``ai.requested``, ``ai.draft_produced`` (model id, prompt hash, citation count,
unsupported count), ``narrative.edited``, ``narrative.accepted``.

A HUMAN ALWAYS DECIDES, IN CODE (SPEC §6.4):
  * the assistant holds no handle on any case or alert transition — it reads case facts and
    writes narrative versions, nothing else;
  * an agent identity cannot edit or accept a narrative (403 + ``auth.denied``);
  * a narrative with unsupported sentences cannot be accepted (409), so it can never be
    attached to a decision (case-core's ``propose`` reads :meth:`attachable`);
  * everyone who edited or accepted the narrative is returned by :meth:`editors`, because a
    narrative editor counts as a maker (SPEC §5.3; case-core's approve guard, AT-11);
  * with no model (none configured, or it failed), the draft answers ``model_unavailable`` and
    the manual path — a person writes the sentences — works unchanged.
"""
from __future__ import annotations

import uuid
from typing import Any, Iterable, Mapping, Optional

from .citations import build_evidence, verify
from .common import Actor, AuditSink, Refused, require_human, require_reader
from .facts import CaseFacts, case_or_404
from .graph import build_graph
from .model_port import ROLE, ModelPort, ModelUnavailable, build_prompt, parse_reply, prompt_hash
from .screening import ScreeningService
from .store import InvestigatorStore

AGENT = Actor(ROLE, "agent", frozenset())
AI_DRAFT_LABEL = "AI draft, not reviewed"
STATUSES = ("ai_draft_unreviewed", "edited", "accepted")


class NarrativeAssistant:
    def __init__(self, facts: CaseFacts, store: InvestigatorStore, audit: AuditSink,
                 screening: ScreeningService, model: Optional[ModelPort] = None, *,
                 enabled: bool = True):
        self.facts = facts
        self.store = store
        self.audit = audit
        self.screening = screening
        self.model = model
        self.enabled = enabled

    # -- the evidence set ------------------------------------------------------------------------
    def evidence(self, case_id: str, extra: Iterable[Mapping[str, Any]] = ()):
        case = case_or_404(self.facts, case_id)
        graph = build_graph(self.facts, case.subject_customer_ids, depth=1, max_nodes=150,
                            flagged=set(case.flagged_txn_ids), case_id=case_id)
        return build_evidence(self.facts, case, graph=graph, hits=self.store.hits(case_id),
                              extra=extra)

    # -- draft ---------------------------------------------------------------------------------
    def draft(self, case_id: str, *, actor: Actor) -> dict[str, Any]:
        require_human(actor, self.audit, action="ai.request", object_type="case",
                      object_id=case_id)
        ev = self.evidence(case_id)
        self.audit.emit(actor=actor, action="ai.requested", object_type="case",
                        object_id=case_id, after={"feature": "narrative_draft",
                                                  "agent": ROLE,
                                                  "evidence_records": len(ev.records)})
        if not self.enabled or self.model is None:
            return self._unavailable(case_id, "the AI assistant is not configured")
        prompt = build_prompt(case_id, list(ev.records.values()))
        try:
            answer = self.model.complete(prompt)
            sentences = parse_reply(answer.get("text", ""))
        except ModelUnavailable as why:
            return self._unavailable(case_id, str(why))
        checked = verify(sentences, ev)
        previous = self.store.versions(case_id)
        row = self._row(case_id, len(previous) + 1, checked, produced_by=AGENT.label,
                        model_id=str(answer.get("model_id") or "unknown"),
                        prompt_hash=prompt_hash(prompt), status="ai_draft_unreviewed",
                        based_on=None, edited_by=[])
        stored = self.store.add_version(row)
        self.audit.emit(actor=AGENT, action="ai.draft_produced", object_type="narrative",
                        object_id=row["narrative_id"], after={
                            "case_id": case_id, "version": row["version"],
                            "model_id": row["model_id"], "prompt_hash": row["prompt_hash"],
                            "citations": len(checked["citations"]),
                            "unsupported": checked["unsupported_sentences"],
                            "removed_citations": len(checked["removed_citations"]),
                            "requested_by": actor.label})
        return {"status": "drafted", "narrative": self._public(stored)}

    def _unavailable(self, case_id: str, why: str) -> dict[str, Any]:
        return {"status": "model_unavailable", "case_id": case_id,
                "message": f"The AI assistant is unavailable ({why}). Write the narrative "
                           "yourself: the manual path needs no model.",
                "narrative": self.current(case_id)}

    # -- human edit and acceptance -------------------------------------------------------------
    def edit(self, case_id: str, *, actor: Actor, sentences: list[Mapping[str, Any]],
             based_on: Optional[int] = None) -> dict[str, Any]:
        """A person writes or rewrites the narrative (the manual path too: ``based_on`` None
        with no earlier version). Checked against the evidence set exactly like a draft."""
        require_human(actor, self.audit, action="narrative.edit", object_type="case",
                      object_id=case_id)
        if not isinstance(sentences, list) or not sentences:
            raise Refused("a narrative is at least one sentence", 422, code="empty")
        versions = self.store.versions(case_id)
        latest = versions[-1] if versions else None
        if latest is not None and based_on != latest["version"]:
            raise Refused(f"the narrative is at version {latest['version']}; edit that one",
                          409, code="stale_version", detail={"current": latest["version"]})
        if latest is None and based_on is not None:
            raise Refused("there is no narrative version to edit", 409, code="stale_version")
        checked = verify([{"text": s.get("text", ""), "refs": list(s.get("refs") or [])}
                          for s in sentences if isinstance(s, Mapping)], self.evidence(case_id))
        if not checked["sentences"]:
            raise Refused("a narrative is at least one sentence", 422, code="empty")
        editors = list(dict.fromkeys([*(latest["edited_by"] if latest else []), actor.label]))
        row = self._row(case_id, (latest["version"] + 1) if latest else 1, checked,
                        produced_by=actor.label, model_id=None, prompt_hash=None,
                        status="edited", based_on=latest["version"] if latest else None,
                        edited_by=editors)
        stored = self.store.add_version(row)
        before_texts = [s["text"] for s in (latest["sentences"] if latest else [])]
        after_texts = [s["text"] for s in checked["sentences"]]
        self.audit.emit(actor=actor, action="narrative.edited", object_type="narrative",
                        object_id=row["narrative_id"],
                        before={"version": latest["version"] if latest else None,
                                "unsupported": latest["unsupported_sentences"] if latest
                                else None,
                                "produced_by": latest["produced_by"] if latest else None},
                        after={"case_id": case_id, "version": row["version"],
                               "unsupported": checked["unsupported_sentences"],
                               "sentences_added": len(set(after_texts) - set(before_texts)),
                               "sentences_removed": len(set(before_texts) - set(after_texts))})
        return {"status": "edited", "narrative": self._public(stored)}

    def accept(self, case_id: str, *, actor: Actor, version: int) -> dict[str, Any]:
        require_human(actor, self.audit, action="narrative.accept", object_type="case",
                      object_id=case_id)
        versions = self.store.versions(case_id)
        if not versions:
            raise Refused("there is no narrative to accept", 404, code="not_found")
        latest = versions[-1]
        if version != latest["version"]:
            raise Refused(f"the narrative is at version {latest['version']}; accept that one",
                          409, code="stale_version", detail={"current": latest["version"]})
        if latest["status"] == "accepted":
            raise Refused("this version is already accepted", 409, code="already_accepted")
        if latest["unsupported_sentences"]:
            n = latest["unsupported_sentences"]
            raise Refused(f"{n} unsupported sentence{'s' if n != 1 else ''} remain: rewrite or "
                          "delete them before accepting", 409, code="unsupported_sentences",
                          detail={"unsupported": n})
        self.store.mark_accepted(case_id, version, actor.label)
        self.audit.emit(actor=actor, action="narrative.accepted", object_type="narrative",
                        object_id=latest["narrative_id"],
                        before={"status": latest["status"]},
                        after={"case_id": case_id, "version": version,
                               "produced_by": latest["produced_by"],
                               "ai_drafted": latest["produced_by"].startswith("agent:"),
                               "edited_by": latest["edited_by"]})
        return {"status": "accepted", "narrative": self.current(case_id)}

    # -- reads and the guards case-core uses -------------------------------------------------
    def current(self, case_id: str) -> Optional[dict[str, Any]]:
        versions = self.store.versions(case_id)
        return self._public(versions[-1]) if versions else None

    def view(self, case_id: str, *, actor: Actor) -> dict[str, Any]:
        require_reader(actor, self.audit, object_type="case", object_id=case_id)
        case_or_404(self.facts, case_id)
        versions = self.store.versions(case_id)
        return {"case_id": case_id,
                "narrative": self._public(versions[-1]) if versions else None,
                "history": [{"version": v["version"], "status": v["status"],
                             "produced_by": v["produced_by"], "model_id": v["model_id"],
                             "unsupported_sentences": v["unsupported_sentences"],
                             "created_at": str(v["created_at"])} for v in versions],
                "editors": self.editors(case_id),
                "attachable": self.attachable(case_id)}

    def editors(self, case_id: str) -> list[str]:
        """Every person who edited or accepted the narrative: each counts as a maker."""
        out: list[str] = []
        for v in self.store.versions(case_id):
            out.extend(v["edited_by"] or [])
            if v["accepted_by"]:
                out.append(v["accepted_by"])
        return list(dict.fromkeys(out))

    def attachable(self, case_id: str) -> bool:
        """The narrative may go on a decision: its latest version is accepted, with no
        unsupported sentence."""
        versions = self.store.versions(case_id)
        return bool(versions) and versions[-1]["status"] == "accepted" \
            and not versions[-1]["unsupported_sentences"]

    # -- rows ----------------------------------------------------------------------------------
    @staticmethod
    def _row(case_id: str, version: int, checked: Mapping[str, Any], **kw: Any) -> dict:
        return {"narrative_id": f"nar_{uuid.uuid4().hex[:12]}", "case_id": case_id,
                "version": version, "body": checked["body"],
                "sentences": checked["sentences"], "citations": checked["citations"],
                "unsupported_sentences": checked["unsupported_sentences"],
                "removed_citations": checked["removed_citations"], **kw}

    @staticmethod
    def _public(v: Mapping[str, Any]) -> dict[str, Any]:
        total = len(v["sentences"])
        cited = total - int(v["unsupported_sentences"])
        return {
            "narrative_id": v["narrative_id"], "case_id": v["case_id"], "version": v["version"],
            "status": v["status"],
            "label": AI_DRAFT_LABEL if v["status"] == "ai_draft_unreviewed" else None,
            "body": v["body"], "sentences": v["sentences"], "citations": v["citations"],
            "removed_citations": v["removed_citations"],
            "unsupported_sentences": v["unsupported_sentences"],
            "support": {"cited": cited, "total": total,
                        "text": f"{cited} of {total} sentences cited"},
            "produced_by": v["produced_by"], "model_id": v["model_id"],
            "prompt_hash": v["prompt_hash"], "based_on": v["based_on"],
            "edited_by": v["edited_by"], "accepted_by": v["accepted_by"],
            "accepted_at": str(v["accepted_at"]) if v["accepted_at"] else None,
        }


__all__ = ["AGENT", "AI_DRAFT_LABEL", "NarrativeAssistant"]
