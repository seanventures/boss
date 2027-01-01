"""Read a rulebook (PDF, HTML or text) into obligations, by rule.

Deterministic and scripted: no model, no network. PDF text comes from the shared reader
(``document_text.pdf_pages``); HTML is flattened with the standard-library parser. Both become the
same list of lines, and one reader turns lines into obligations.

What a rulebook looks like to this reader (the synthetic one in ``synthetic.py`` is the
reference):

* header lines ``Version: 2.0``, ``Effective: 2027-01-01``, ``Status: in force|draft``,
  ``Issued by: <regulator>`` (or HTML ``<meta name="rulebook-version">`` etc.);
* numbered headings ``2. Incident reporting`` and numbered paragraphs ``2.1 A firm must ...``;
* an optional ``Applies to: a, b`` line under a heading (or before the first heading, for the
  whole rulebook);
* a paragraph is an obligation when it holds a modal (must, shall, must not, may not, is required
  to, is prohibited from, should, may) or is marked ``[Withdrawn]``.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date
from html.parser import HTMLParser
from typing import Any, Optional, Sequence

from .model import Obligation, ObligationRefused, ParsedRulebook, slug

MAX_BYTES = 20 * 1024 * 1024

_MODALS = (
    (re.compile(r"\b(?:must|shall|may)\s+not\b|\b(?:is|are)\s+prohibited\s+from\b|\bmust\s+never\b", re.I),
     "prohibition"),
    (re.compile(r"\b(?:must|shall)\b|\b(?:is|are)\s+required\s+to\b", re.I), "requirement"),
    (re.compile(r"\bshould\b", re.I), "recommendation"),
    (re.compile(r"\bmay\b", re.I), "permission"),
)
_SUBJECT = re.compile(
    r"^(?P<s>.{2,80}?)\s+(?:must|shall|may|should|is required|are required|is prohibited|are prohibited)\b", re.I)
_LEADING = re.compile(r"^(?:an?|the|each|every|all|any)\s+", re.I)
_WITHDRAWN = re.compile(r"\[(?:withdrawn|repealed|revoked|deleted)\]|\((?:withdrawn|repealed|revoked|deleted)\)", re.I)
_NUMBERED = re.compile(r"^(?P<num>\d+(?:\.\d+)*)\.?\s+(?P<rest>\S.*)$")
_META = re.compile(r"^(?P<k>version|effective|status|issued by|applies to|regulator)[ \t]*:[ \t]*(?P<v>\S.*)$", re.I)
_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september",
     "october", "november", "december"], start=1)}
_DMY = re.compile(r"\b(\d{1,2})\s+(" + "|".join(_MONTHS) + r")\s+(\d{4})\b", re.I)

#: Data-class tags, by words in the obligation text. Order is the tag order in output (sorted).
DATA_CLASS_WORDS = {
    "personal_data": ("personal data", "personal information", "customer data", "data subject"),
    "transaction_data": ("transaction",),
    "payment_data": ("payment data", "payment instruction", "payment card", "card number", "cardholder"),
    "customer_identity": ("identity verification", "customer due diligence", "know your customer",
                          "verify the identity", "beneficial owner"),
    "authentication": ("credential", "password", "authentication", "access control"),
    "incident_data": ("incident", "breach"),
    "records": ("record", "retain", "retention", "archive"),
    "security_logs": ("audit log", "security log", "log of", "logging"),
}


def sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def parse_date(value: str) -> Optional[str]:
    """The first date in ``value`` as ISO ``YYYY-MM-DD``, else None."""
    m = _ISO.search(value or "")
    if m:
        try:
            return date(int(m[1]), int(m[2]), int(m[3])).isoformat()
        except ValueError:
            return None
    m = _DMY.search(value or "")
    if m:
        try:
            return date(int(m[3]), _MONTHS[m[2].lower()], int(m[1])).isoformat()
        except ValueError:
            return None
    return None


def classify(text: str) -> Optional[str]:
    for pattern, kind in _MODALS:
        if pattern.search(text):
            return kind
    return None


def data_classes_of(text: str) -> list[str]:
    low = text.lower()
    return sorted(tag for tag, words in DATA_CLASS_WORDS.items() if any(w in low for w in words))


def _subject_of(text: str) -> str:
    m = _SUBJECT.match(text.strip())
    if not m:
        return ""
    return _LEADING.sub("", m["s"].strip()).strip().lower()


def _effective_in(text: str) -> Optional[str]:
    m = re.search(r"(?:with effect from|effective(?: from)?|from)\s+([^.;,]{4,30})", text, re.I)
    return parse_date(m[1]) if m else None


# ── lines ──────────────────────────────────────────────────────────────────────────────────────

class _Line:
    __slots__ = ("kind", "text", "page")

    def __init__(self, kind: str, text: str, page: Optional[int]) -> None:
        self.kind, self.text, self.page = kind, text, page  # kind: h (heading), p (unit), t (text)


class _Html(HTMLParser):
    BLOCK = {"p", "li", "div", "tr", "br", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6",
             "ul", "ol", "table", "dt", "dd", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[_Line] = []
        self.meta: dict[str, str] = {}
        self.title = ""
        self._buf: list[str] = []
        self._tag = ""
        self._skip = 0
        self._in_title = False

    def _flush(self) -> None:
        text = " ".join("".join(self._buf).split())
        self._buf = []
        if text:
            kind = "h" if self._tag in {"h1", "h2", "h3", "h4", "h5", "h6"} else "p"
            self.lines.append(_Line(kind, text, None))

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag in {"script", "style"}:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "meta" and a.get("name") and a.get("content"):
            self.meta[a["name"].lower()] = a["content"]
        elif tag in self.BLOCK:
            self._flush()
            self._tag = tag

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self._skip = max(0, self._skip - 1)
        elif tag == "title":
            self._in_title = False
        elif tag in self.BLOCK:
            self._flush()
            self._tag = ""

    def handle_data(self, data):
        if self._skip:
            return
        if self._in_title:
            self.title += data
        else:
            self._buf.append(data)

    def close(self):
        super().close()
        self._flush()


def _html_lines(payload: bytes) -> tuple[list[_Line], dict[str, str], str]:
    try:
        body = payload.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ObligationRefused("The HTML file is not UTF-8 text.") from error
    parser = _Html()
    parser.feed(body)
    parser.close()
    return parser.lines, parser.meta, " ".join(parser.title.split())


def _text_lines(pages: Sequence[str]) -> list[_Line]:
    out: list[_Line] = []
    for number, page in enumerate(pages, start=1):
        for raw in str(page).replace("\r\n", "\n").split("\n"):
            line = " ".join(raw.split())
            if line:
                out.append(_Line("t", line, number))
    return out


def sniff(payload: bytes, filename: str = "") -> str:
    if payload[:5] == b"%PDF-":
        return "pdf"
    head = payload[:2048].lstrip().lower()
    if filename.lower().endswith((".html", ".htm")) or head.startswith((b"<!doctype html", b"<html")):
        return "html"
    return "text"


def _read(payload: bytes, filename: str) -> tuple[str, list[_Line], dict[str, str], str]:
    if not payload:
        raise ObligationRefused(f"'{filename}' is empty.")
    if len(payload) > MAX_BYTES:
        raise ObligationRefused(f"'{filename}' is over {MAX_BYTES // (1024 * 1024)} MB.")
    fmt = sniff(payload, filename)
    if fmt == "pdf":
        from ..document_text import DocumentTextError, pdf_pages

        try:
            return fmt, _text_lines(pdf_pages(payload, filename)), {}, ""
        except DocumentTextError as error:
            raise ObligationRefused(str(error)) from error
    if fmt == "html":
        lines, meta, title = _html_lines(payload)
        return fmt, lines, meta, title
    if b"\x00" in payload:
        raise ObligationRefused(f"'{filename}' is not a PDF, HTML or text file.")
    try:
        body = payload.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ObligationRefused(f"'{filename}' is not UTF-8 text, HTML or a PDF.") from error
    return fmt, _text_lines(body.split("\f")), {}, ""


# ── the reader ─────────────────────────────────────────────────────────────────────────────────

def _is_heading(num_rest: str) -> bool:
    return len(num_rest) <= 100 and not num_rest.rstrip().endswith((".", ";", ":")) and classify(num_rest) is None \
        and not _WITHDRAWN.search(num_rest)


def parse_rulebook(payload: bytes, filename: str = "rulebook", *, title: Optional[str] = None,
                   version: Optional[str] = None, regulator: Optional[str] = None,
                   effective_date: Optional[str] = None) -> ParsedRulebook:
    """Parse ``payload`` (PDF, HTML or text) into a ``ParsedRulebook``. Arguments override what
    the header says. Refused in words when no version can be found or no obligation is stated."""
    fmt, lines, meta, html_title = _read(payload, filename)
    head: dict[str, str] = {k.lower().replace("rulebook-", ""): v for k, v in meta.items()}
    doc_scope: list[str] = []
    sec_scope: list[str] = []
    section, heading = "", ""
    first_text = ""
    # Units: numbered paragraphs join their continuation lines.
    units: list[dict[str, Any]] = []
    for line in lines:
        m_meta = _META.match(line.text)
        if m_meta:
            k, v = m_meta["k"].lower(), m_meta["v"].strip()
            if k == "applies to":
                scope = [s.strip().lower() for s in re.split(r"[;,]", v) if s.strip()]
                units.append({"kind": "scope", "scope": scope})
            else:
                head.setdefault({"issued by": "regulator"}.get(k, k), v)
            continue
        m_num = _NUMBERED.match(line.text)
        if line.kind == "h" or (m_num and _is_heading(m_num["rest"]) and "." not in m_num["num"]):
            num = m_num["num"] if m_num else ""
            label = (m_num["rest"] if m_num else line.text).strip()
            if line.kind == "h" and not m_num and not first_text and not html_title:
                first_text = label
                continue
            units.append({"kind": "heading", "num": num, "label": label})
            continue
        if not first_text and not m_num and line.kind == "t":
            first_text = line.text
            continue
        if m_num:
            units.append({"kind": "para", "num": m_num["num"], "text": m_num["rest"].strip(),
                          "page": line.page})
        elif line.kind == "p":
            units.append({"kind": "para", "num": "", "text": line.text, "page": line.page})
        elif units and units[-1]["kind"] == "para":
            units[-1]["text"] += " " + line.text
        elif not head.get("regulator") and not units:
            head["regulator"] = line.text
    skipped: list[str] = []
    found: list[Obligation] = []
    seen: dict[str, int] = {}
    counter: dict[str, int] = {}
    for unit in units:
        if unit["kind"] == "scope":
            (sec_scope if section else doc_scope)[:] = unit["scope"]
            continue
        if unit["kind"] == "heading":
            section, heading, sec_scope = unit["num"] or slug(unit["label"]), unit["label"], []
            continue
        body = unit["text"].strip()
        withdrawn = bool(_WITHDRAWN.search(body))
        kind = classify(body)
        if kind is None and not withdrawn:
            skipped.append(f"{unit['num'] or '(unnumbered)'}: no obligation verb")
            continue
        if unit["num"]:
            key = unit["num"]
        else:
            counter[section] = counter.get(section, 0) + 1
            key = f"{section or 'body'}#{counter[section]}"
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            key = f"{key}#{seen[key]}"
        subject = _subject_of(body)
        scope = list(sec_scope or doc_scope or ([subject] if subject else []))
        found.append(Obligation(
            key=key, text=" ".join(body.split()), section=section or "", heading=heading,
            page=unit.get("page"), type=kind or "requirement",
            applies_to=scope, effective_date=_effective_in(body), effective_explicit=bool(_effective_in(body)),
            status="withdrawn" if withdrawn else "in_force", data_classes=data_classes_of(body)))
    resolved_version = str(version or head.get("version") or "").strip().lstrip("vV")
    if not resolved_version:
        raise ObligationRefused("No version found: add a 'Version: x.y' line to the rulebook, or "
                                "pass the version when ingesting.")
    if not found:
        raise ObligationRefused("No obligation found: the rulebook states no paragraph with must, "
                                "shall, may, should or a prohibition.")
    doc_effective = effective_date or parse_date(head.get("effective", ""))
    status = "draft" if "draft" in head.get("status", "").lower() else "in_force"
    for o in found:
        o.effective_date = o.effective_date or doc_effective
        if status == "draft" and o.status == "in_force":
            o.status = "draft"
    return ParsedRulebook(
        title=(title or html_title or first_text or filename).strip()[:200], version=resolved_version,
        regulator=(regulator or head.get("regulator") or "").strip()[:200], effective_date=doc_effective,
        status=status, source_format=fmt, source_sha256=sha256(payload), obligations=found, skipped=skipped)
