"""Problems: findings that belong together, a candidate origin, and lifecycle.

One cause often shows up as many findings: nginx memory climbs, then connection resets, then
upstream 5xx, then traffic drops, possibly in five regions at once. Grouping turns those into
**one problem**.

How it works, in plain words:

1. **Time.** Two findings may belong together when they overlap or start within ``tau_s``
   (10 minutes) of each other.
2. **Structure.** ...and they share a service, are the same signal (in different regions), or
   their services are neighbours in the **topology** you pass in (an adjacency dict, e.g. from a
   health skill's dependencies or the knowledge graph). Without a topology, time alone is used,
   but stricter: half of ``tau_s`` and the windows must overlap by at least 30%.
3. **Problems are connected components** of that graph. Weekly pattern shifts, windows they
   explain, and chronic burns never join a problem: they are not incidents.
4. **Candidate origin.** Within a problem, members are ordered by start. When series data is
   given, the cross-correlation between neighbours at lags up to +/-15 minutes says which one
   moves first (kept when |correlation| >= 0.5). The origin is the member that leads most,
   then the earliest, then a resource signal (saturation, memory, queue) over a symptom. It is
   a hint for root cause, not a causal claim.
5. **Lifecycle** against the previous report's problems: a problem whose members overlap a
   previous one's by Jaccard >= ``match_jaccard`` is **ongoing** if it continues within
   ``ongoing_gap_s`` of where that one ended, otherwise **recurring**; anything else is **new**.
   Previous problems with no match are **resolved**.

Severity of a problem = the worst finding + 10 x log2(number of services), capped at 100.
Its **level** (Sev2 or Sev3) is the worst Grafana line a member breached; with no breach, the
strongest member's score maps to it by the documented floors (severity.HARD_FLOORS: 70 and
up is Sev2, anything lower Sev3). ``sev_why`` says which rule applied.

**Below the team's line.** A finding on a signal with Sev lines that never reached them is
context, never a problem on its own: it joins no problem, unless a peer comparison fires with
strong evidence (p at most ``STRONG_PEER_P``), and then the problem is marked ``below_line``.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Optional, Sequence

import numpy as np

from .detect.windows import NOT_INCIDENTS, Finding
from .series import Series, SeriesKey

#: A below-the-line peer finding this certain may still open a problem (marked below_line).
STRONG_PEER_P = 1e-6
RESOURCE_KINDS = frozenset({"saturation", "queue"})
RESOURCE_FINDINGS = frozenset({"saturation", "leak"})
MAX_COMPONENT = 50
LEADLAG_MAX_S = 900
LEADLAG_MIN_RHO = 0.5


@dataclass
class Problem:
    id: str
    signature: str
    members: list[str]                 # sorted "signal|service|region|direction"
    finding_ids: list[str]             # ordered by start
    start: int
    end: int
    regions: list[str]
    services: list[str]
    signals: list[str]
    severity: int
    origin: Optional[str]              # finding id
    origin_reason: str = ""
    lead_lag: list[dict] = field(default_factory=list)
    status: str = "new"                # new | ongoing | recurring
    previous_id: Optional[str] = None
    sev: str = "sev3"                  # sev2 | sev3: see the module doc
    sev_why: str = ""
    below_line: bool = False           # only below-the-line members (a strong peer finding)

    def to_dict(self) -> dict:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, d: Mapping) -> "Problem":
        allowed = cls.__dataclass_fields__
        return cls(**{k: v for k, v in d.items() if k in allowed})


@dataclass
class GroupResult:
    problems: list[Problem]
    resolved: list[dict]               # previous problems with no match: id, signature, end


def _canon_member(m: str) -> str:
    from .series import canonical_signal_id

    sig, sep, rest = str(m).partition("|")
    return canonical_signal_id(sig) + sep + rest


def member_sig(f: Finding) -> str:
    return f"{f.key.signal}|{f.key.service or ''}|{f.key.region or ''}|{f.direction}"


def _hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:16]


class _DSU:
    def __init__(self, n: int):
        self.p = list(range(n))

    def find(self, a: int) -> int:
        while self.p[a] != a:
            self.p[a] = self.p[self.p[a]]
            a = self.p[a]
        return a

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


def _adjacent(topology: Mapping[str, Iterable[str]], a: SeriesKey, b: SeriesKey) -> bool:
    if not topology:
        return False
    names_a = {n for n in (a.service, f"{a.region}:{a.service}" if a.service else None) if n}
    names_b = {n for n in (b.service, f"{b.region}:{b.service}" if b.service else None) if n}
    for x in names_a:
        if names_b & set(topology.get(x, ())):
            return True
    for y in names_b:
        if names_a & set(topology.get(y, ())):
            return True
    return False


def _overlap_jaccard(a: Finding, b: Finding) -> float:
    inter = max(0, min(a.end, b.end) - max(a.start, b.start))
    union = max(a.end, b.end) - min(a.start, b.start)
    return inter / union if union > 0 else 0.0


def _linked(a: Finding, b: Finding, topology, tau: int) -> bool:
    has_topo = bool(topology)
    close = (a.start <= b.end + tau and b.start <= a.end + tau) or abs(a.start - b.start) <= tau
    if not close:
        return False
    same_service = a.key.service is not None and a.key.service == b.key.service
    same_signal = a.key.signal == b.key.signal
    if same_service or same_signal:
        return True
    if has_topo:
        return _adjacent(topology, a.key, b.key)
    # no topology: time alone, stricter
    return abs(a.start - b.start) <= tau // 2 and _overlap_jaccard(a, b) >= 0.3


def _std_window(s: Series, t0: int, t1: int) -> Optional[np.ndarray]:
    m = (s.t >= t0) & (s.t < t1)
    x = s.v[m]
    if x.size < 6 or np.isnan(x).mean() > 0.3:
        return None
    x = np.where(np.isnan(x), np.nanmedian(x), x)
    d = np.diff(x)                       # changes, not levels: shared trends do not correlate
    sd = d.std()
    return (d - d.mean()) / sd if sd > 0 else None


def _lead_lag(a: Series, b: Series, t0: int, t1: int) -> Optional[tuple[int, float]]:
    """(lag_s, rho): positive lag means ``a`` moves first."""
    if a.step_s != b.step_s:
        return None
    xa, xb = _std_window(a, t0, t1), _std_window(b, t0, t1)
    if xa is None or xb is None or xa.size != xb.size:
        return None
    max_lag = LEADLAG_MAX_S // a.step_s
    best = (0, 0.0)
    n = xa.size
    for lag in range(-max_lag, max_lag + 1):
        if lag >= 0:
            u, v = xa[:n - lag], xb[lag:]
        else:
            u, v = xa[-lag:], xb[:n + lag]
        if u.size < 5:
            continue
        rho = float(np.mean(u * v))
        if abs(rho) > abs(best[1]) + 1e-12:
            best = (lag * a.step_s, rho)
    return best if abs(best[1]) >= LEADLAG_MIN_RHO else None


def group(findings: Sequence[Finding], topology: Optional[Mapping[str, Iterable[str]]] = None,
          *, tau_s: int = 600, series: Optional[Mapping[SeriesKey, Series]] = None,
          previous: Optional[Sequence[Mapping]] = None, ongoing_gap_s: int = 3600,
          match_jaccard: float = 0.5) -> GroupResult:
    """Group findings into problems (see module doc). Deterministic for the same input."""
    fs = sorted([f for f in findings if f.kind not in NOT_INCIDENTS and not f.explained
                 and (not f.below_threshold or strong_below(f))],
                key=lambda f: (f.start, f.key.sort_tuple(), f.id))
    n = len(fs)
    dsu = _DSU(n)
    order = np.argsort([f.start for f in fs], kind="stable")
    starts = [fs[i].start for i in order]
    # sweep: only pairs whose starts are close enough or whose windows overlap can link
    for ii in range(n):
        i = int(order[ii])
        for jj in range(ii + 1, n):
            j = int(order[jj])
            if starts[jj] > max(fs[i].end, fs[i].start) + tau_s:
                break
            if _linked(fs[i], fs[j], topology, tau_s):
                dsu.union(i, j)
    comps: dict[int, list[int]] = {}
    for i in range(n):
        comps.setdefault(dsu.find(i), []).append(i)
    groups: list[list[Finding]] = []
    for root in sorted(comps):
        members = [fs[i] for i in comps[root]]
        if len(members) > MAX_COMPONENT:
            by_svc: dict[str, list[Finding]] = {}
            for f in members:
                by_svc.setdefault(f.key.service or "", []).append(f)
            groups.extend(by_svc[k] for k in sorted(by_svc))
        else:
            groups.append(members)

    problems = [_problem(g, topology, series) for g in groups]
    problems.sort(key=lambda p: (-p.severity, p.start, p.id))
    resolved = _lifecycle(problems, previous or [], ongoing_gap_s, match_jaccard)
    return GroupResult(problems=problems, resolved=resolved)


def strong_below(f: Finding) -> bool:
    """May a below-the-line finding still open a problem? Only a peer comparison this sure."""
    return f.kind == "peer_outlier" and math.isfinite(f.p_value) and f.p_value <= STRONG_PEER_P


def problem_level(members: Sequence[Finding]) -> tuple[str, str]:
    """(sev2 | sev3, why) for a problem: the worst breached line, else the strongest score."""
    from .detect.severity import HARD_FLOORS

    breached = [f for f in members if f.sev in ("sev2", "sev3")]
    if breached:
        worst = min(breached, key=lambda f: (f.sev, -f.severity, f.id))
        line = f" {worst.line:g}" if worst.line is not None else ""
        return worst.sev, (f"{worst.key.signal} breached its {worst.sev.capitalize()} "
                           f"line{line}")
    top = max(members, key=lambda f: (f.severity, f.id))
    floor = HARD_FLOORS["threshold_sev2"]
    level = "sev2" if top.severity >= floor else "sev3"
    return level, (f"no Grafana line breached; strongest finding {top.key.signal} "
                   f"({top.kind.replace('_', ' ')}) scores {top.severity}: {floor} and up is "
                   f"Sev2, lower Sev3")


def _problem(members: list[Finding], topology, series) -> Problem:
    members = sorted(members, key=lambda f: (f.start, f.key.sort_tuple(), f.id))
    sigs = sorted({member_sig(f) for f in members})
    services = sorted({f.key.service for f in members if f.key.service})
    regions = sorted({f.key.region for f in members if f.key.region})
    signals = sorted({f.key.signal for f in members})
    worst = max(f.severity for f in members)
    sev = min(100, int(round(worst + 10 * math.log2(max(1, len(services))))))
    leads: dict[str, int] = {f.id: 0 for f in members}
    lead_lag = []
    if series and len(members) > 1:
        t0 = min(f.start for f in members) - 3600
        t1 = max(f.end for f in members) + 3600
        for i, a in enumerate(members):
            for b in members[i + 1:]:
                if a.key == b.key:
                    continue
                if not (a.key.region == b.key.region or _adjacent(topology or {}, a.key, b.key)):
                    continue
                sa, sb = series.get(a.key), series.get(b.key)
                if sa is None or sb is None:
                    continue
                ll = _lead_lag(sa, sb, t0, t1)
                if ll is None or ll[0] == 0:
                    continue
                lag, rho = ll
                first, second = (a, b) if lag > 0 else (b, a)
                leads[first.id] += 1
                lead_lag.append({"leader": first.id, "follower": second.id,
                                 "lag_s": abs(lag), "rho": round(rho, 3)})

    def resource(f: Finding) -> int:
        return 1 if f.kind in RESOURCE_FINDINGS or "mem" in f.key.signal.lower() else 0

    origin = min(members, key=lambda f: (-leads[f.id], f.start, -resource(f), f.id))
    reason_bits = []
    if leads[origin.id]:
        reason_bits.append(f"moves first against {leads[origin.id]} neighbour(s)")
    reason_bits.append("earliest start" if origin.start == members[0].start else "")
    if resource(origin):
        reason_bits.append("resource signal")
    reason = ", ".join(b for b in reason_bits if b)
    level, level_why = problem_level(members)
    below = all(f.below_threshold for f in members)
    if below:
        level_why += "; below the team's line (a strong peer comparison)"
    pid = _hash(sorted(f.id for f in members))
    return Problem(id=pid, signature=_hash(sigs), members=sigs,
                   finding_ids=[f.id for f in members], start=min(f.start for f in members),
                   end=max(f.end for f in members), regions=regions, services=services,
                   signals=signals, severity=sev, origin=origin.id, origin_reason=reason,
                   lead_lag=lead_lag, sev=level, sev_why=level_why, below_line=below)


def _lifecycle(problems: list[Problem], previous: Sequence[Mapping], gap: int,
               threshold: float) -> list[dict]:
    prev = [dict(p) for p in previous]
    used: set[int] = set()
    for p in problems:
        mine = set(p.members)
        best, best_j = None, 0.0
        for k, q in enumerate(prev):
            # members stored before duplicate ids became label-safe say "x~2": read as "x__2"
            theirs = {_canon_member(x) for x in q.get("members") or []}
            if not theirs:
                continue
            j = len(mine & theirs) / len(mine | theirs)
            if j >= threshold and (j > best_j or (j == best_j and best is not None
                                                  and str(q.get("id")) < str(prev[best]["id"]))):
                best, best_j = k, j
        if best is None:
            p.status = "new"
            continue
        used.add(best)
        q = prev[best]
        p.previous_id = q.get("id")
        p.status = "ongoing" if int(q.get("end", 0)) >= p.start - gap else "recurring"
    return [{"id": q.get("id"), "signature": q.get("signature"), "end": q.get("end"),
             "status": "resolved"} for k, q in enumerate(prev) if k not in used]
