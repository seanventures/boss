"""AN AGENT'S CITATIONS, IN WORDS, WHEREVER ITS PROSE REACHES A PERSON (laptop chain 2026-12-01).

Agents cite what the knowledge pack showed them as ``[L:kgn_…]`` (a learning), ``[R:kgn_…]`` (a
rule) or ``[D:kgn_…]`` (a document's clause) — the markers learning_writeback logs as reuse. The
run report printed the Engineer's note as "matching fixes confirmed by
[L:kgn_30613b06…]/[L:kgn_cae0b7eb…]/[L:kgn_33889b99…]". Ids are plumbing: every surface that shows
an agent's prose to a person (run report, PR, review notes, console views) passes it through
``in_words`` — a run of markers becomes "3 earlier learnings", one becomes "an earlier learning".
The stored text keeps its markers (the writeback reads them); only what is shown changes.
The console's answer view links them by title instead (apps/web/lib/answer-citations.ts).
"""
from __future__ import annotations

import re
from typing import Any

_ONE = r"\[(?:L|R|D):kgn_[A-Za-z0-9_]+\]"
#: One citation, or several joined by "/", ",", "and" or spaces: one phrase.
_RUN = re.compile(rf"\(?{_ONE}(?:\s*(?:/|,|;|\band\b|&)?\s*{_ONE})*\)?")
_TAG = re.compile(r"\[(L|R|D):")
_NOUN = {"L": ("an earlier learning", "earlier learnings"),
         "R": ("a project rule", "project rules"),
         "D": ("a cited document", "cited documents")}
#: A bare graph id left in prose ("see kgn_ab12cd34ef") says nothing to a person either.
_BARE = re.compile(r"\s*\(?\bkgn_[0-9a-f]{8,}\b\)?")


def _phrase(match: "re.Match[str]") -> str:
    raw = match.group(0)
    tags = _TAG.findall(raw)
    kinds = sorted(set(tags))
    if len(kinds) == 1:
        one, many = _NOUN[kinds[0]]
        words = one if len(tags) == 1 else f"{len(tags)} {many}"
    else:
        words = f"{len(tags)} earlier learnings and rules"
    opens, closes = raw.startswith("("), raw.endswith(")")
    return ("(" if opens else "") + words + (")" if closes else "")


def in_words(text: Any) -> Any:
    """``text`` with every citation marker (and bare kg id) as plain words; non-strings and
    text with no marker come back unchanged."""
    if not isinstance(text, str) or "kgn_" not in text:
        return text
    out = _RUN.sub(_phrase, text)
    out = _BARE.sub("", out)
    return re.sub(r"[ \t]{2,}", " ", out)
