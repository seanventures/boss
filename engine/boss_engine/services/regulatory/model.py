"""The obligation model: what one obligation of a rulebook is, and the words around it.

An OBLIGATION is one duty, permission or prohibition a rulebook states, held verbatim with where
it came from (rulebook, version, section) and a few facts read from the text by rule: its type,
who it applies to, when it takes effect, its status and the classes of data it touches. Nothing
here calls a model; the parser fills these in from the text.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

#: The ontology pack that grants the ``rulebook_version`` and ``obligation`` kinds.
PACK_ID = "banking-regulatory"
KIND_RULEBOOK_VERSION = "rulebook_version"
KIND_OBLIGATION = "obligation"

OBLIGATION_TYPES = ("requirement", "prohibition", "recommendation", "permission")
OBLIGATION_STATUSES = ("in_force", "withdrawn", "draft")


class ObligationRefused(ValueError):
    """An ingest or a query refused, in words a person can act on."""


@dataclass
class Obligation:
    """One obligation as parsed (not yet stored). ``key`` is stable across versions of the same
    rulebook (the paragraph number the rulebook itself prints, else section#n), so a new version
    can be compared with the old one."""

    key: str
    text: str
    section: str = ""
    heading: str = ""
    page: Optional[int] = None
    type: str = "requirement"
    applies_to: list[str] = field(default_factory=list)
    effective_date: Optional[str] = None
    #: True when the paragraph itself states its date (else it inherits the rulebook's).
    effective_explicit: bool = False
    status: str = "in_force"
    data_classes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ParsedRulebook:
    title: str
    version: str
    regulator: str = ""
    effective_date: Optional[str] = None
    status: str = "in_force"
    source_format: str = "text"
    source_sha256: str = ""
    obligations: list[Obligation] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")[:80]


def version_key(version: str) -> tuple:
    """Order versions: dotted numbers compare by number, anything else after them by text."""
    parts = re.split(r"[.\-]", str(version or "").lstrip("vV"))
    return tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in parts if p != "")
