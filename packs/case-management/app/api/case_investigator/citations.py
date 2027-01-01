"""The case evidence set and the citation contract (SPEC §6.3).

Every factual sentence of a narrative cites one or more records of the case's evidence set:
``txn:<id>``, ``kyc:<customer_id>.<field>``, ``edge:<graph edge id>``, ``hit:<hit_id>``,
``note:<id>``, ``attachment:<id>``, ``precedent:<case_id>``. After generation — and after
every human edit, by the same code — the server checks each sentence:

  * a citation that does not resolve to a record of THIS case's evidence set is removed (kept
    in ``removed_citations`` for the audit trail), and its sentence — like a sentence with no
    citation at all — is **unsupported**;
  * a figure in the sentence (an amount, a date, a year or a count) must match a value of a
    cited record — or, for a count, the number of records cited — or the sentence is
    **unsupported**.

So a hallucinated citation can never survive into a stored version: it is either removed or it
never existed. ``assert_citations_resolve`` is the invariant the tests hold every stored
version to.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping, Optional

from .facts import CaseFacts, Case, jsonable

SOURCE_TYPES = ("txn", "kyc", "edge", "hit", "note", "attachment", "precedent")
KYC_FIELDS = ("display_name", "type", "country", "date_of_birth", "kyc_risk_rating",
              "pep_status", "segment")
MAX_TXNS = 60
MAX_EDGES = 30

_REF = re.compile(r"^(txn|kyc|edge|hit|note|attachment|precedent):\S{1,200}$")
_DATE = re.compile(r"(?<![\w-])(\d{4}-\d{2}-\d{2})(?:[T ][\d:]+Z?)?(?![\w-])")
_NUMBER = re.compile(r"(?<![\w.,-])(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?(?![\w-]|,\d)")


@dataclass
class Evidence:
    """The records one narrative may cite, keyed by ref."""

    case_id: str
    records: dict = field(default_factory=dict)

    def add(self, ref: str, source_type: str, source_id: str, fields: Mapping[str, Any],
            excerpt: str) -> None:
        self.records[ref] = {"ref": ref, "source_type": source_type, "source_id": source_id,
                             "fields": jsonable(dict(fields)), "excerpt": excerpt[:300]}

    def __contains__(self, ref: str) -> bool:
        return ref in self.records

    def get(self, ref: str) -> Optional[dict[str, Any]]:
        return self.records.get(ref)


def build_evidence(facts: CaseFacts, case: Case, *, graph: Optional[Mapping[str, Any]] = None,
                   hits: Iterable[Mapping[str, Any]] = (),
                   extra: Iterable[Mapping[str, Any]] = ()) -> Evidence:
    """The evidence set of one case: its subjects' KYC fields, their transactions (flagged
    first), the depth-1 graph edges, the current screening hits, and the team-visible notes.
    ``mlro_only`` notes are never sent to the model (tipping-off, SPEC §7.3). ``extra`` lets
    case-core add attachments and precedents in the same record shape."""
    ev = Evidence(case.case_id)
    flagged = set(case.flagged_txn_ids)
    for cid in case.subject_customer_ids:
        c = facts.customer(cid)
        if c is None:
            continue
        for f in KYC_FIELDS:
            value = getattr(c, f, None)
            if value in (None, ""):
                continue
            ev.add(f"kyc:{cid}.{f}", "kyc", f"{cid}.{f}", {f: value},
                   f"{f.replace('_', ' ')}: {value}")
        txns = []
        for a in facts.accounts_of(cid):
            txns.extend(facts.transactions_of(a.account_id))
        txns.sort(key=lambda t: (t.txn_id not in flagged, t.booked_at, t.txn_id))
        for t in txns[:MAX_TXNS]:
            cp = facts.counterparty(t.counterparty_id)
            fields = {"booked_at": t.booked_at, "amount": t.amount, "currency": t.currency,
                      "direction": t.direction, "channel": t.channel,
                      "counterparty": cp.name if cp else t.counterparty_id,
                      "account_id": t.account_id, "memo": t.memo,
                      "flagged": t.txn_id in flagged}
            ev.add(f"txn:{t.txn_id}", "txn", t.txn_id, fields,
                   f"{t.booked_at[:10]} {t.direction} {format(t.amount, 'f')} {t.currency} "
                   f"{fields['counterparty']}")
    if graph:
        names = {n["id"]: n["label"] for n in graph.get("nodes", [])}
        money = [e for e in graph.get("edges", []) if e.get("kind") == "transacted_with"]
        money.sort(key=lambda e: (not e.get("flagged"), -int(e.get("count") or 0), e["id"]))
        for e in money[:MAX_EDGES]:
            fields = {"from": names.get(e["source"], e["source"]),
                      "to": names.get(e["target"], e["target"]), "kind": e["kind"],
                      "count": e.get("count"), "totals": e.get("totals"),
                      "txn_ids": e.get("txn_ids")}
            ev.add(f"edge:{e['id']}", "edge", e["id"], fields,
                   f"{fields['from']} -> {fields['to']}: {e.get('count')} transactions")
    for h in hits:
        fields = {"list": h["list_name"], "subject": h["subject_name"],
                  "matched_name": h["matched_name"], "score": h["match_score"],
                  "strength": h["strength"], "disposition": h["disposition"],
                  "disposition_reason": h.get("disposition_reason")}
        ev.add(f"hit:{h['hit_id']}", "hit", h["hit_id"], fields,
               f"{h['list_name']} {h['matched_name']} score {h['match_score']} "
               f"({h['disposition']})")
    for n in facts.notes_of(case.case_id):
        if n.visibility != "team":
            continue
        ev.add(f"note:{n.note_id}", "note", n.note_id, {"body": n.body, "author": n.author},
               n.body)
    for r in extra:
        ref = str(r.get("ref") or "")
        kind = ref.partition(":")[0]
        if _REF.match(ref) and kind in ("attachment", "precedent"):
            ev.add(ref, kind, ref.partition(":")[2], r.get("fields") or {},
                   str(r.get("excerpt") or ""))
    return ev


# -- figures ----------------------------------------------------------------------------------

def _decimal(text: str) -> Optional[Decimal]:
    try:
        return Decimal(text.replace(",", ""))
    except (InvalidOperation, ValueError):
        return None


def figures_in(sentence: str) -> tuple[list[str], list[Decimal]]:
    """(dates, numbers) a sentence states. Digits inside identifiers (``txn_0042``, ``cus-7``)
    are not figures; a date's own digits are not counted twice."""
    dates = [m.group(1) for m in _DATE.finditer(sentence)]
    rest = _DATE.sub(" ", sentence)
    numbers = []
    for m in _NUMBER.finditer(rest):
        value = _decimal(m.group(1) + (m.group(2) or ""))
        if value is not None:
            numbers.append(value)
    return dates, numbers


def _values(value: Any) -> Iterable[Any]:
    if isinstance(value, Mapping):
        for v in value.values():
            yield from _values(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _values(v)
    else:
        yield value


def _record_figures(records: list[Mapping[str, Any]]) -> tuple[set[str], set[Decimal]]:
    dates: set[str] = set()
    numbers: set[Decimal] = set()
    for r in records:
        for v in _values(r["fields"]):
            if isinstance(v, bool) or v is None:
                continue
            if isinstance(v, (int, float, Decimal)):
                numbers.add(Decimal(str(v)))
                continue
            text = str(v)
            whole = _decimal(text) if re.fullmatch(r"-?[\d,]+(\.\d+)?", text) else None
            if whole is not None:
                numbers.add(abs(whole))
                continue
            d, n = figures_in(text)
            dates.update(d)
            numbers.update(n)
    return dates, numbers


def check_sentence(text: str, refs: list[str], evidence: Evidence) -> dict[str, Any]:
    """One sentence against the evidence set: which citations resolve, and whether it is
    supported."""
    text = " ".join(str(text or "").split())
    wanted = [str(r).strip() for r in refs or [] if str(r).strip()]
    kept = list(dict.fromkeys(r for r in wanted if r in evidence))
    removed = [r for r in wanted if r not in evidence]
    why = ""
    if not text:
        why = "empty sentence"
    elif removed:
        # SPEC §6.3: the unresolved citation is removed AND its sentence is marked unsupported
        # — a sentence that leaned on an invented record is not rescued by a real one beside it.
        why = f"cites {removed[0]}, which is not a record of this case"
    elif not kept:
        why = "no citation"
    else:
        cited = [evidence.get(r) for r in kept]
        known_dates, known_numbers = _record_figures(cited)
        years = {d[:4] for d in known_dates}
        counts = {Decimal(len(kept))}
        for st in SOURCE_TYPES:
            k = sum(1 for c in cited if c["source_type"] == st)
            if k:
                counts.add(Decimal(k))
        dates, numbers = figures_in(text)
        for d in dates:
            if d not in known_dates:
                why = f"the date {d} is in no cited record"
                break
        if not why:
            for n in numbers:
                if n in known_numbers or n in counts:
                    continue
                if n == n.to_integral_value() and 1900 <= n <= 2100 and str(int(n)) in years:
                    continue
                why = f"the figure {n} is in no cited record"
                break
    return {"text": text, "refs": kept, "removed_refs": removed, "supported": not why,
            "why": why}


def verify(sentences: Iterable[Mapping[str, Any]], evidence: Evidence) -> dict[str, Any]:
    """Check every sentence, number the citations in order of first use, and render the body
    (markdown, ``[n]`` after each supported sentence)."""
    checked = [check_sentence(s.get("text", ""), list(s.get("refs") or s.get("citations") or []),
                              evidence) for s in sentences]
    checked = [c for c in checked if c["text"]]
    numbers: dict[str, int] = {}
    citations: list[dict[str, Any]] = []
    parts: list[str] = []
    removed: list[dict[str, Any]] = []
    for i, c in enumerate(checked):
        for r in c["removed_refs"]:
            removed.append({"sentence": i, "ref": r})
        marks = []
        if c["supported"]:
            for r in c["refs"]:
                if r not in numbers:
                    numbers[r] = len(numbers) + 1
                    rec = evidence.get(r) or {}
                    citations.append({"n": numbers[r], "source_type": rec.get("source_type"),
                                      "source_id": rec.get("source_id"), "ref": r,
                                      "excerpt": rec.get("excerpt", "")})
                marks.append(f"[{numbers[r]}]")
        c["citations"] = [numbers[r] for r in c["refs"]] if c["supported"] else []
        parts.append(c["text"] + (" " + "".join(marks) if marks else " [unsupported]"))
    unsupported = sum(1 for c in checked if not c["supported"])
    return {"sentences": checked, "citations": citations, "removed_citations": removed,
            "unsupported_sentences": unsupported, "supported_sentences":
            len(checked) - unsupported, "body": " ".join(parts)}


def assert_citations_resolve(version: Mapping[str, Any], evidence: Evidence) -> None:
    """THE INVARIANT: every citation a stored narrative version carries resolves to a record of
    its case's evidence set, and every supported sentence's citations are numbered in it."""
    for c in version.get("citations") or []:
        if c.get("ref") not in evidence:
            raise AssertionError(f"citation [{c.get('n')}] -> {c.get('ref')} is not a record of "
                                 f"case {evidence.case_id}")
    numbered = {c["n"] for c in version.get("citations") or []}
    for s in version.get("sentences") or []:
        for r in s.get("refs") or []:
            if s.get("supported") and r not in evidence:
                raise AssertionError(f"sentence cites {r}, which is not a record of the case")
        for n in s.get("citations") or []:
            if n not in numbered:
                raise AssertionError(f"sentence cites [{n}], which has no citation entry")


__all__ = ["Evidence", "KYC_FIELDS", "SOURCE_TYPES", "assert_citations_resolve",
           "build_evidence", "check_sentence", "figures_in", "verify"]
