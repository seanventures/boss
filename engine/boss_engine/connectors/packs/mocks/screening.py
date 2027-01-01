"""Mock: sanctions/PEP screening (G12). Fuzzy name matching with scores over the shared
dataset's watchlist. Deterministic: scoring is pure string arithmetic (no RNG at screen time),
so the same query against the same seed answers the same matches with the same scores.

Scoring (0..1): the best of the entry's name and aliases, each judged as a blend of
  * whole-string similarity (difflib.SequenceMatcher on the normalised names), and
  * fuzzy token overlap (each word matched to its best counterpart, both directions),
with an exact normalised match pinned to 1.0. A one-letter typo stays a near-miss (> 0.9), a
reordering of the same words stays alive, an unrelated name falls away. It is a MOCK: honest
enough to exercise a pack's threshold/triage logic, not a production matcher.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any, Mapping, Optional

from ..contract import ConnectorSpec, Health, OperationSpec, PackConnectorBase
from ..registry import REGISTRY
from ..synthetic import SyntheticDataset

_WORDS = re.compile(r"[^a-z0-9]+")

#: Below this a candidate is noise, whatever the caller's threshold.
FLOOR = 0.3
DEFAULT_THRESHOLD = 0.65


def normalise(name: str) -> str:
    return " ".join(w for w in _WORDS.split(str(name).strip().lower()) if w)


def _token_overlap(ta: list[str], tb: list[str]) -> float:
    """Each word matched to its best counterpart (SequenceMatcher), averaged both directions,
    so 'Testermann' still finds 'Testerman' and a reordered name keeps full overlap."""
    def one_way(xs: list[str], ys: list[str]) -> float:
        return sum(max(SequenceMatcher(None, x, y).ratio() for y in ys) for x in xs) / len(xs)
    return (one_way(ta, tb) + one_way(tb, ta)) / 2


def similarity(query: str, candidate: str) -> float:
    """0..1. Exact normalised match is exactly 1.0; otherwise a blend of whole-string sequence
    similarity and fuzzy token overlap, rounded to 4 places so scores compare stably."""
    a, b = normalise(query), normalise(candidate)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    seq = SequenceMatcher(None, a, b).ratio()
    overlap = _token_overlap(a.split(), b.split())
    return round(0.6 * seq + 0.4 * overlap, 4)


@REGISTRY.register
class SanctionsScreeningMock(PackConnectorBase):
    spec = ConnectorSpec(
        key="mock_screening",
        label="Sanctions/PEP screening (mock)",
        description="Fuzzy name screening against a seeded synthetic watchlist; every match "
                    "carries a 0..1 score and the list it hit (SANCTIONS-EX / PEP-EX).",
        kind="mock",
        capabilities=("screen", "read"),
        operations=(
            OperationSpec("screen_name", "screen",
                          "Matches at or above `threshold`, best first.",
                          params=("name",), optional=("threshold",)),
            OperationSpec("list_watchlist", "read", "The whole synthetic watchlist."),
        ),
    )

    def __init__(self, config: Optional[Mapping[str, Any]] = None, *, seed: int = 0):
        super().__init__(config, seed=seed)
        self.dataset = SyntheticDataset(seed)

    def op_list_watchlist(self) -> list[dict[str, Any]]:
        return list(self.dataset.watchlist)

    def op_screen_name(self, name: str,
                       threshold: float = DEFAULT_THRESHOLD) -> list[dict[str, Any]]:
        cut = max(float(threshold), FLOOR)
        matches = []
        for entry in self.dataset.watchlist:
            score = max(similarity(name, candidate)
                        for candidate in [entry["name"], *entry["aliases"]] or [""])
            if score >= cut:
                matches.append({"entry_id": entry["id"], "matched_name": entry["name"],
                                "list": entry["list"], "kind": entry["kind"],
                                "country": entry["country"], "score": score,
                                "synthetic": True})
        # Best first; ties broken by entry id so the order never depends on dict order.
        return sorted(matches, key=lambda m: (-m["score"], m["entry_id"]))

    def health(self) -> Health:
        return Health(ok=True, detail="watchlist loaded",
                      checks={"watchlist_entries": len(self.dataset.watchlist)})


__all__ = ["DEFAULT_THRESHOLD", "FLOOR", "SanctionsScreeningMock", "normalise", "similarity"]
