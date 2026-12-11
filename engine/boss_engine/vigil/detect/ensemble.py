"""Ensemble: combine the detectors' candidate windows and decide which to keep.

Candidates from different detectors on the same series and in the same direction that overlap
(or come within the merge gap) form one window. Its bounds come from the level detectors
(primary, second vote, count test, hard rules); CUSUM only votes, so a long accumulation cannot
chain unrelated windows together.

Rules (``ensemble`` setting):

- ``"primary+1"`` (default): keep a window when a **primary** detector for the signal kind
  fired **and** at least one other detector agrees; or a primary alone is very strong (z at
  least 1.5x its opening threshold and at least twice the minimum duration). Traffic has two
  co-primaries (count test and same-time-of-week baseline), so either can lead.
- ``"any"``: keep a window any level detector proposed.
- ``"majority"``: keep a window when more than half of the detectors that ran agree.

In every mode CUSUM only confirms: a window only CUSUM saw is never reported.

With ``hard_rules`` on, a hard rule (traffic stopped, saturation, throttling, page-level burn)
keeps a window whatever the vote.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .windows import Candidate

VOTE_ONLY = frozenset({"cusum"})


@dataclass
class Cluster:
    s: int
    e: int
    direction: str
    members: list[Candidate] = field(default_factory=list)
    accepted: bool = False
    reason: str = ""

    @property
    def votes(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for c in self.members:
            out[c.detector] = max(out.get(c.detector, 0.0), c.score)
        return out

    @property
    def hard(self) -> list[str]:
        return sorted({c.hard for c in self.members if c.hard})

    def best(self, detector: str) -> Optional[Candidate]:
        cs = [c for c in self.members if c.detector == detector]
        return max(cs, key=lambda c: (c.score, -c.s)) if cs else None


def cluster(cands: list[Candidate], merge_gap: int) -> list[Cluster]:
    """Group candidates into windows (deterministic: sorted by start, then detector)."""
    out: list[Cluster] = []
    for d in ("up", "down"):
        mine = sorted([c for c in cands if c.direction == d], key=lambda c: (c.s, c.e, c.detector))
        bounding = [c for c in mine if c.detector not in VOTE_ONLY]
        voters = [c for c in mine if c.detector in VOTE_ONLY]
        cl: list[Cluster] = []
        for c in bounding:
            if cl and c.s <= cl[-1].e + merge_gap:
                cl[-1].e = max(cl[-1].e, c.e)
                cl[-1].members.append(c)
            else:
                cl.append(Cluster(s=c.s, e=c.e, direction=d, members=[c]))
        for v in voters:
            hit = [k for k in cl if k.s <= v.e + merge_gap and v.s <= k.e + merge_gap]
            for k in hit:
                k.members.append(v)
            if not hit:
                cl.append(Cluster(s=v.s, e=v.e, direction=d, members=[v]))
        out.extend(cl)
    out.sort(key=lambda k: (k.s, k.direction))
    return out


def decide(cl: Cluster, *, rule: str, primary=None, applicable: int, hard_rules: bool,
           strong_z: float, strong_len: int) -> Cluster:
    """Accept or reject a window. ``primary`` is one detector name or a tuple of co-primaries."""
    prim = set((primary,) if isinstance(primary, str) else (primary or ()))
    votes = cl.votes
    if hard_rules and cl.hard:
        cl.accepted, cl.reason = True, "hard rule: " + ", ".join(cl.hard)
        return cl
    level_votes = {d for d in votes if not _hard_only(cl, d)}
    # CUSUM only ever confirms: a window it alone proposed is never enough, in any mode.
    if not (level_votes - VOTE_ONLY):
        cl.accepted, cl.reason = False, "only an accumulation vote"
        return cl
    if rule == "any":
        cl.accepted, cl.reason = True, "any detector"
        return cl
    if rule == "majority":
        need = applicable // 2 + 1
        cl.accepted = len(level_votes) >= need
        cl.reason = f"{len(level_votes)} of {applicable} detectors agree"
        return cl
    # primary+1
    hit = sorted(prim & level_votes)
    if hit:
        if len(level_votes) >= 2:
            others = sorted(level_votes - {hit[0]})
            cl.accepted, cl.reason = True, f"{hit[0]} + " + ", ".join(others)
            return cl
        best = cl.best(hit[0])
        if best and best.score >= strong_z and (best.e - best.s + 1) >= strong_len:
            cl.accepted, cl.reason = True, "primary alone, strong and sustained"
            return cl
    cl.accepted, cl.reason = False, "not enough agreement"
    return cl


def _hard_only(cl: Cluster, detector: str) -> bool:
    """A detector whose only candidates here are hard-rule ones does not cast a level vote
    when hard rules are off (they are rules, not statistics)."""
    return all(c.hard for c in cl.members if c.detector == detector)
