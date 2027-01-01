"""The deterministic scorer: lexical (TF-IDF cosine over stemmed words plus a few control concepts)
and graph-neighbour evidence. Pure functions on plain data; no database, no network, no model.

Lexical.   Each text becomes a bag of stemmed words (identifier names are split at camelCase and
snake_case first) plus one ``c:<concept>`` token for each control concept it touches (access,
change, records, monitoring, third party, ...), so "a user signs in" and "authentication" meet.
The score is the cosine of the TF-IDF vectors, the IDF taken over the corpus being searched.

Graph.     Obligation -> control: an obligation whose SECTION sibling, or a near-identical
obligation, is already confirmed to a control makes that control likelier; so does a control whose
confirmed code reads like the obligation. Control -> code: a symbol whose callers, callees and
file siblings also match the control scores higher than one that matches alone (one hop, and a
symbol with no lexical evidence of its own is never proposed on its neighbours' account).

The final score is ``min(1, lexical + graph)``; graph evidence is capped so it can confirm a
match, never make one.
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

SCORER_VERSION = "lexgraph.v1"

_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]*")
_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")

STOPWORDS = frozenset("""
a an and are as at be been being by can could do does for from had has have if in into is it its may
must of on or other shall should such than that the their them then there these they this those to
under upon was were will with within without which who whom would any all each every per via
entity entities institution institutions firm firms organisation organization ensure ensures
maintain maintained require required requires requirement appropriate adequate relevant
""".split())

#: Words that mean the same control area. The concept token is added to a text that uses any of them.
CONCEPTS: dict[str, frozenset[str]] = {
    "access": frozenset("""access authenticate authentication login logon credential password privilege
        entitlement permission authorize authorization authorise role identity mfa multifactor
        leaver joiner mover deprovision provisioning unauthorized unauthorised""".split()),
    "change": frozenset("""change release deploy deployment deploying rollback patch version
        configuration promote promotion pipeline merge review approve approval segregation""".split()),
    "records": frozenset("""record retention retain archive archival erasure delete deletion destroy
        disposal evidence log trail documentation immutable store storage backup retrieval""".split()),
    "monitoring": frozenset("""monitor monitoring alert alerting detect detection surveillance threshold
        anomaly incident breach reconcile reconciliation review report reporting""".split()),
    "third_party": frozenset("""vendor supplier outsource outsourcing outsourced provider thirdparty
        subcontract contractor onboarding due diligence""".split()),
}
_CONCEPT_OF: dict[str, list[str]] = defaultdict(list)
for _name, _words in CONCEPTS.items():
    for _w in _words:
        _CONCEPT_OF[_w].append(_name)

#: How much a concept token weighs beside a real word (a hint, not a match).
CONCEPT_WEIGHT = 0.5
#: Graph evidence can add at most this much to a lexical score.
GRAPH_CAP = 0.3


def stem(word: str) -> str:
    """A light suffix stripper, enough to fold plurals and verb forms (change, changes, changed and
    changing all become ``chang``). Deterministic, no lexicon."""
    w = word.lower()
    for suffix, cut, keep in (("ies", 3, "y"), ("ing", 3, ""), ("ed", 2, ""), ("ly", 2, ""), ("s", 1, "")):
        if w.endswith(suffix) and len(w) - len(suffix) >= 3:
            if suffix == "s" and w.endswith(("ss", "us", "is")):
                continue
            w = w[:-cut] + keep
            break
    if len(w) > 4 and w.endswith("e"):
        w = w[:-1]
    return w


def words(value: str) -> list[str]:
    """Lowercase words of a text or identifier, stemmed, without stopwords."""
    out: list[str] = []
    for token in _WORD.findall(value or ""):
        parts = _CAMEL.findall(token) if not token.islower() else [token]
        for part in (parts or [token]):
            raw = part.lower()
            if len(raw) < 2 or raw in STOPWORDS:
                continue
            out.append(stem(raw))
    return out


def tokens(value: str, *, weight: int = 1) -> Counter:
    """Term counts of a text, with concept tokens. ``weight`` repeats the text (a title counts more)."""
    terms: Counter = Counter()
    raw_words = [w.lower() for t in _WORD.findall(value or "") for w in (_CAMEL.findall(t) or [t])]
    for w in words(value):
        terms[w] += weight
    for w in raw_words:
        for concept in _CONCEPT_OF.get(w, ()) or _CONCEPT_OF.get(stem(w), ()):
            terms[f"c:{concept}"] += weight * CONCEPT_WEIGHT
    return terms


class Corpus:
    """An IDF over a set of documents, and the cosine of a query against any of them."""

    def __init__(self, documents: Mapping[str, Counter]):
        self.documents = dict(documents)
        n = max(1, len(self.documents))
        df: Counter = Counter()
        for terms in self.documents.values():
            df.update(terms.keys())
        self.idf = {t: math.log(1 + n / c) for t, c in df.items()}
        self._vectors = {k: self._vector(v) for k, v in self.documents.items()}

    def _vector(self, terms: Mapping[str, float]) -> dict[str, float]:
        vec = {t: (1 + math.log(c)) * self.idf.get(t, math.log(2 + len(self.documents)))
               for t, c in terms.items() if c > 0}
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        return {t: v / norm for t, v in vec.items()}

    def query_vector(self, terms: Mapping[str, float]) -> dict[str, float]:
        return self._vector(terms)

    @staticmethod
    def cosine(a: Mapping[str, float], b: Mapping[str, float]) -> float:
        if len(a) > len(b):
            a, b = b, a
        return sum(v * b.get(t, 0.0) for t, v in a.items())

    def score(self, query: Mapping[str, float], key: str) -> float:
        return self.cosine(self.query_vector(query), self._vectors[key])

    def shared(self, query: Mapping[str, float], key: str, limit: int = 6) -> list[str]:
        """The words (not concepts) both sides carry, heaviest first: the reason in words."""
        doc = self._vectors[key]
        q = self.query_vector(query)
        common = [(q[t] * doc[t], t) for t in q if t in doc and not t.startswith("c:")]
        return [t for _, t in sorted(common, reverse=True)[:limit]]

    def shared_concepts(self, query: Mapping[str, float], key: str) -> list[str]:
        doc = self._vectors[key]
        return sorted(t[2:] for t in self.query_vector(query) if t.startswith("c:") and t in doc)


def similarity(a: Mapping[str, float], b: Mapping[str, float]) -> float:
    """Cosine of two term bags with no corpus weighting (for small comparisons)."""
    def norm(v):
        n = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {t: x / n for t, x in v.items()}
    return Corpus.cosine(norm(a), norm(b))


@dataclass
class Proposal:
    """One scored candidate link, with the evidence a reviewer reads."""
    src: str                      # obligation id, or control id
    dst: str                      # control id, or code node key
    score: float
    lexical: float
    graph: float
    rationale: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"src": self.src, "dst": self.dst, "confidence": round(self.score, 4),
                "lexical": round(self.lexical, 4), "graph": round(self.graph, 4),
                "rationale": self.rationale, "evidence": self.evidence}


def control_terms(control: Mapping[str, Any]) -> Counter:
    """A control's words: title twice, description, owner role and domain once."""
    terms = tokens(str(control.get("title") or ""), weight=2)
    terms.update(tokens(str(control.get("description") or "")))
    terms.update(tokens(str(control.get("owner_role") or "").replace("_", " ")))
    domain = str(control.get("domain") or "")
    if domain in CONCEPTS:
        terms[f"c:{domain}"] += CONCEPT_WEIGHT
    return terms


def obligation_terms(obligation: Mapping[str, Any]) -> Counter:
    from .model import scope_text

    terms = tokens(str(obligation.get("text") or ""))
    terms.update(tokens(scope_text(obligation.get("scope"))))
    return terms


def _section_family(section: str) -> str:
    """The clause a section belongs to: ``4.2.1`` and ``4.2.3`` share ``4.2``; ``Art. 9(1)(a)`` and
    ``Art. 9(1)(b)`` share ``Art. 9(1)``."""
    s = (section or "").strip()
    if not s:
        return ""
    m = re.match(r"^(.*?)[.\s]?(?:\([a-z0-9]+\)|\.?[A-Za-z0-9]+)$", s)
    family = (m.group(1) if m else s).strip(" .")
    return family if family and family != s else s


def propose_controls(
    obligations: Sequence[Mapping[str, Any]],
    controls: Sequence[Mapping[str, Any]],
    *,
    confirmed: Iterable[tuple[str, str]] = (),
    obligation_texts: Mapping[str, Mapping[str, Any]] | None = None,
    control_code_text: Mapping[str, str] | None = None,
    top_k: int = 3,
    min_score: float = 0.15,
) -> list[Proposal]:
    """For each obligation, its best ``top_k`` controls scoring at least ``min_score``.

    ``confirmed``: (obligation id, control id) pairs a person already confirmed (the graph
    evidence). ``obligation_texts``: those obligations' records, by id, so siblings and near
    duplicates can be found. ``control_code_text``: per control id, the words of the code it is
    confirmed to be implemented by. Only ``active`` and ``draft`` controls are candidates."""
    live = [c for c in controls if str(c.get("control_status") or "active") != "retired"]
    if not live or not obligations:
        return []
    corpus = Corpus({c["control_id"]: control_terms(c) for c in live})
    by_id = {c["control_id"]: c for c in live}
    known = dict(obligation_texts or {})
    confirmed_by_control: dict[str, list[str]] = defaultdict(list)
    for oid, cid in confirmed:
        if cid in by_id:
            confirmed_by_control[cid].append(oid)
    code_docs = {cid: tokens(t) for cid, t in (control_code_text or {}).items() if t and cid in by_id}
    out: list[Proposal] = []
    for obl in obligations:
        oid = obl["id"]
        query = obligation_terms(obl)
        family = _section_family(str(obl.get("section") or ""))
        scored: list[Proposal] = []
        for cid, control in by_id.items():
            lexical = corpus.score(query, cid)
            if lexical <= 0:
                continue
            graph = 0.0
            notes: list[str] = []
            evidence: dict[str, Any] = {"shared_terms": corpus.shared(query, cid),
                                        "shared_concepts": corpus.shared_concepts(query, cid)}
            sibling = 0.0
            sibling_id = ""
            sibling_same_clause = False
            for other in confirmed_by_control.get(cid, ()):
                if other == oid:
                    continue
                rec = known.get(other) or {}
                same = bool(family) and _section_family(str(rec.get("section") or "")) == family
                near = similarity(query, obligation_terms({"text": rec.get("text", ""),
                                                           "scope": rec.get("scope")})) if rec else 0.0
                weight = max(0.6 if same else 0.0, near)
                if weight > sibling:
                    sibling, sibling_id, sibling_same_clause = weight, other, same and weight == 0.6
            if sibling >= 0.3:
                graph += 0.15 * sibling
                notes.append(f"obligation {sibling_id} "
                             f"{'in the same clause' if sibling_same_clause else 'with similar wording'} "
                             f"is already confirmed to this control")
                evidence["sibling_obligation"] = sibling_id
            code = code_docs.get(cid)
            if code:
                code_sim = similarity(query, code)
                if code_sim > 0.05:
                    graph += 0.25 * code_sim
                    notes.append("its confirmed code reads like the obligation")
                    evidence["code_similarity"] = round(code_sim, 4)
            graph = min(graph, GRAPH_CAP)
            score = min(1.0, lexical + graph)
            if score < min_score:
                continue
            reason = _reason(evidence, lexical)
            if notes:
                reason += "; " + "; ".join(notes)
            scored.append(Proposal(oid, cid, score, lexical, graph, reason, evidence))
        scored.sort(key=lambda p: (-p.score, p.dst))
        out.extend(scored[:max(1, top_k)])
    return out


def _reason(evidence: Mapping[str, Any], lexical: float) -> str:
    bits = []
    if evidence.get("shared_terms"):
        bits.append("shares the words " + ", ".join(evidence["shared_terms"]))
    if evidence.get("shared_concepts"):
        bits.append("same control area: " + ", ".join(c.replace("_", " ") for c in evidence["shared_concepts"]))
    return ("; ".join(bits) or "weak word overlap") + f" (lexical {lexical:.2f})"


def propose_code(
    controls: Sequence[Mapping[str, Any]],
    symbols: Sequence[Mapping[str, Any]],
    edges: Iterable[tuple[str, str]] = (),
    *,
    top_k: int = 5,
    min_score: float = 0.2,
) -> list[Proposal]:
    """For each control, the code nodes that most plausibly implement it.

    ``symbols``: dicts with ``key``, ``kind`` (symbol, endpoint or file), ``name`` and ``path``.
    ``edges``: (source key, target key) between code nodes, any kind (calls, imports, defines):
    treated as undirected neighbours."""
    live = [c for c in controls if str(c.get("control_status") or "active") != "retired"]
    if not live or not symbols:
        return []
    docs = {s["key"]: _code_terms(s) for s in symbols}
    corpus = Corpus(docs)
    neighbours: dict[str, set[str]] = defaultdict(set)
    for a, b in edges:
        if a in docs and b in docs and a != b:
            neighbours[a].add(b)
            neighbours[b].add(a)
    by_key = {s["key"]: s for s in symbols}
    out: list[Proposal] = []
    for control in live:
        query = control_terms(control)
        own = {k: corpus.score(query, k) for k in docs}
        scored: list[Proposal] = []
        for key, lexical in own.items():
            if lexical <= 0.05:
                continue
            around = sorted((own[n] for n in neighbours.get(key, ()) if by_key[n]["kind"] != "file"),
                            reverse=True)[:2]
            graph = min(GRAPH_CAP, 0.5 * (sum(around) / 2 if around else 0.0)) if around else 0.0
            score = min(1.0, lexical + graph)
            if score < min_score:
                continue
            shared = corpus.shared(query, key)
            evidence = {"shared_terms": shared, "neighbours": [
                n for n in sorted(neighbours.get(key, ()), key=lambda n: -own[n])[:2] if own[n] > 0.05]}
            reason = ("name or path shares " + ", ".join(shared) if shared else "concept overlap") + \
                f" (lexical {lexical:.2f})"
            if graph > 0:
                reason += f"; neighbouring code also matches (+{graph:.2f})"
            scored.append(Proposal(control["control_id"], key, score, lexical, graph, reason, evidence))
        scored.sort(key=lambda p: (-p.score, p.dst))
        out.extend(scored[:max(1, top_k)])
    return out


def _code_terms(node: Mapping[str, Any]) -> Counter:
    """A code node's words: its name twice (the strongest evidence), its path once."""
    name = str(node.get("name") or "").split(":")[-1]
    terms = tokens(name.replace(".", " ").replace("_", " "), weight=2)
    terms.update(tokens(str(node.get("path") or "").replace("/", " ").replace(".", " ").replace("_", " ")))
    return terms
