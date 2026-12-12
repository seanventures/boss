"""System health: how a period is rated, availability first (DESIGN 6.1).

For every service in every region (a **unit**), over the period:

1. **Availability.** The SLI is chosen from what exists, in this order:
   1. *request-based*: good requests / all requests. An ``availability`` series with request
      volume (its value is the success ratio), or an ``errors`` series with volume
      (availability = 1 - errors / requests);
   2. *probes*: an ``availability`` series marked as probes (label ``sli_source=probe``, or a
      signal name containing "probe"): the share of successful probes;
   3. *time-based*: any other ``availability`` series (1 = up, 0 = down): the share of time up.

   **Data plane**: a ``traffic`` series on the data plane also costs availability when traffic
   drops below what was expected (the "silent outage": no errors, just no traffic). Each
   downward traffic finding counts the missing requests (expected minus served, through the
   window) as failed. **Control plane** units use their success rate (and probes) only.
2. **Latency.** The share of time latency met its target (a skill's target per signal), or,
   without a target, the share of time outside latency anomaly windows.
3. **Errors.** Error-budget burn: the period's error ratio against ``1 - error_slo``.
4. **Saturation.** Headroom: the 99th percentile utilisation (100 up to 70%, 0 at 100%); a
   leak due to hit its limit within a week caps it at 50.
5. **Anomaly load.** 100 minus half the summed severity of the unit's findings.

Each component becomes a 0-100 score. For availability, errors and latency the score is 100
with no budget used, 90 with half of it used, 75 with exactly the budget used, and 0 at twice
the budget. The total is
the weighted mean (availability 0.5, latency 0.2, errors 0.15, saturation 0.1, anomaly load
0.05; weights of missing components are shared out among the rest). Then:

- a **missed availability objective caps the score at 69**;
- a stretch of an hour or more (``gap_min_s``) with no data in an availability SLI or a
  data-plane traffic series is a **monitoring gap, not an outage**: it is left out of both the
  good and the total time, the grade's "why" names it with its length, and the grade is
  capped at **Watch** (the period is uncertain, not bad). Real outages are unaffected: an SLI
  below target in the data that exists, or a traffic drop while data is present, still
  counts;
- **unknown availability** makes the unit **Unknown**, never good: no SLI at all, or an SLI
  (or a data-plane traffic series) with less than ``min_coverage`` (80%) of the period
  present. A gap is never read as "up" or as "nothing lost".

**Grades**: Healthy >= 90, Watch 75-89, At risk 60-74, Unhealthy < 60, Unknown.

**Roll-up**: service -> region -> region group -> fleet, weighted by traffic. In a group, tier-0
regions are **worst-of**: one unhealthy tier-0 region makes the group at most that grade. A
region whose units are unknown for more than half its traffic is Unknown. The availability cap
applies at every level: a region, group or fleet whose traffic-weighted availability misses
its objective scores at most 69, where the objective is the traffic-weighted mean of its
members' own objectives (a health skill's target for the services it covers, the settings'
target for the rest).

Weekly pattern shifts, the windows they explain (a reshaped week at a normal level) and
chronic burns are findings only: they never cost availability, traffic or anomaly load.

**Health skills** override the standard model for the services they name. A skill is a plain
dict (parsed from YAML by the skills layer); every field is optional except ``name``:

.. code-block:: yaml

    name: checkout-health         # skill id
    version: "3"
    services: [checkout, payments]   # or "*" for every service
    targets:
      availability: 0.9995        # availability objective
      error_slo: 0.999            # error-budget objective
      latency_share: 0.99         # share of time latency must meet its target
      latency: {p99_latency: 300} # signal -> target in the signal's unit
    weights: {availability: 0.6, latency: 0.2, errors: 0.2}   # partial; renormalised
    grades: {healthy: 95, watch: 85, at_risk: 70}
    availability_cap: 59
    slis:                          # which signals feed each component
      availability: {signal: api_success, source: request}   # request | probe | time
      latency: {signal: p99_latency}
      errors: {signal: http_5xx_ratio}
      saturation: {signal: memory_pct}
    exclude_signals: [debug_metric]

Every result records which model produced it (``standard`` v``MODEL_VERSION``, or the skill's
name and version), so a change of definition never looks like a change of health.
"""
from __future__ import annotations

import math
import warnings
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

import numpy as np

from .detect.windows import NOT_INCIDENTS, Finding
from .series import Series
from .settings import HealthSettings, VigilSettings

MODEL_NAME = "standard"
MODEL_VERSION = "1.0"
COMPONENTS = ("availability", "latency", "errors", "saturation", "anomaly")
GRADES = ("Healthy", "Watch", "At risk", "Unhealthy", "Unknown")


@dataclass(frozen=True)
class RegionInfo:
    """A region as the catalogue describes it. ``timezone`` (IANA name, e.g. Europe/Paris) is
    the local time its baselines use; None means the task's timezone (``detect(timezones=)``
    takes the same mapping)."""
    tier: int = 2
    groups: tuple[str, ...] = ()
    traffic_weight: Optional[float] = None
    timezone: Optional[str] = None


@dataclass
class Model:
    """The effective health model for one unit (standard, or with a skill applied)."""
    name: str
    version: str
    weights: dict[str, float]
    grades: dict[str, float]
    cap: float
    availability_target: float
    error_slo: float
    latency_share: float
    latency_targets: dict[str, float] = field(default_factory=dict)
    min_coverage: float = 0.8
    gap_min_s: int = 3600
    slis: dict[str, dict] = field(default_factory=dict)
    exclude: frozenset = frozenset()

    def ref(self) -> dict:
        return {"name": self.name, "version": self.version}


@dataclass
class UnitHealth:
    region: Optional[str]
    service: Optional[str]
    score: Optional[float]
    grade: str
    availability: Optional[float]
    availability_source: Optional[str]
    availability_missed: bool
    components: dict[str, Optional[float]]
    traffic: float
    model: dict
    why: list[str] = field(default_factory=list)
    # the availability objective this unit was held to (the skill's, or the settings')
    availability_target: Optional[float] = None


@dataclass
class RollupHealth:
    name: str
    score: Optional[float]
    grade: str
    availability: Optional[float]
    traffic: float
    members: list[str]
    worst: Optional[str] = None
    partial: bool = False
    why: list[str] = field(default_factory=list)
    # traffic-weighted objective of the members (each held to its own skill or settings target)
    availability_target: Optional[float] = None


@dataclass
class HealthReport:
    units: list[UnitHealth]
    regions: list[RollupHealth]
    groups: list[RollupHealth]
    fleet: RollupHealth
    models: list[dict]

    def to_dict(self) -> dict:
        def r(x):
            return _round(x.__dict__)
        return {"model": {"name": MODEL_NAME, "version": MODEL_VERSION},
                "models": self.models, "fleet": r(self.fleet),
                "groups": [r(g) for g in self.groups], "regions": [r(g) for g in self.regions],
                "units": [r(u) for u in self.units]}


def _round(d: dict) -> dict:
    out = {}
    for k, v in d.items():
        if isinstance(v, float):
            out[k] = None if not math.isfinite(v) else round(v, 6)
        elif isinstance(v, dict):
            out[k] = _round(v)
        else:
            out[k] = v
    return out


# ---------------------------------------------------------------------------------------------
# Models and skills
# ---------------------------------------------------------------------------------------------

def standard_model(hs: HealthSettings) -> Model:
    return Model(name=MODEL_NAME, version=MODEL_VERSION, weights=dict(hs.weights),
                 grades=dict(hs.grades), cap=hs.availability_cap,
                 availability_target=hs.availability_target, error_slo=hs.error_slo,
                 latency_share=hs.latency_share_target, min_coverage=hs.min_coverage,
                 gap_min_s=hs.gap_min_s)


def validate_skill(skill: Mapping[str, Any]) -> list[str]:
    """Problems with a health-skill definition (empty when it is usable)."""
    p: list[str] = []
    if not isinstance(skill, Mapping):
        return ["skill: must be an object"]
    if not skill.get("name"):
        p.append("name: required")
    svc = skill.get("services", "*")
    if svc != "*" and not (isinstance(svc, (list, tuple)) and all(isinstance(s, str) for s in svc)):
        p.append("services: a list of service names, or \"*\"")
    t = skill.get("targets") or {}
    for k in ("availability", "error_slo", "latency_share"):
        if k in t and not (isinstance(t[k], (int, float)) and 0.5 <= t[k] < 1):
            p.append(f"targets.{k}: a fraction in [0.5, 1)")
    if "latency" in t:
        if not isinstance(t["latency"], Mapping):
            p.append("targets.latency: signal -> target")
        else:
            for sig, v in t["latency"].items():
                if not isinstance(sig, str) or isinstance(v, bool) or \
                        not isinstance(v, (int, float)) or not v > 0:
                    p.append(f"targets.latency.{sig}: a positive number")
    if not isinstance(t, Mapping):
        p.append("targets: an object")
    w = skill.get("weights") or {}
    for k, v in w.items():
        if k not in COMPONENTS:
            p.append(f"weights.{k}: unknown component ({', '.join(COMPONENTS)})")
        elif isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
            p.append(f"weights.{k}: a non-negative number")
    if w and all(isinstance(v, (int, float)) for v in w.values()) and \
            sum(float(v) for v in w.values()) <= 0:
        p.append("weights: at least one weight must be above zero")
    ex = skill.get("exclude_signals")
    if ex is not None and not (isinstance(ex, (list, tuple))
                               and all(isinstance(x, str) for x in ex)):
        p.append("exclude_signals: a list of signal names")
    g = skill.get("grades")
    if g is not None:
        try:
            if not 100 >= g["healthy"] > g["watch"] > g["at_risk"] > 0:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            p.append("grades: healthy > watch > at_risk, all in (0, 100]")
    if "availability_cap" in skill and not (isinstance(skill["availability_cap"], (int, float))
                                            and 0 <= skill["availability_cap"] <= 100):
        p.append("availability_cap: 0-100")
    for comp, d in (skill.get("slis") or {}).items():
        if comp not in COMPONENTS[:4]:
            p.append(f"slis.{comp}: unknown component")
        elif not isinstance(d, Mapping) or not isinstance(d.get("signal"), str) \
                or not d.get("signal"):
            p.append(f"slis.{comp}: needs a signal name (text)")
        elif comp == "availability" and d.get("source", "request") not in ("request", "probe",
                                                                           "time"):
            p.append("slis.availability.source: request, probe or time")
    return p


def apply_skill(base: Model, skill: Mapping[str, Any]) -> Model:
    """The standard model with a health skill's overrides applied."""
    t = skill.get("targets") or {}
    w = dict(base.weights)
    if skill.get("weights"):
        w = {k: float(skill["weights"].get(k, 0.0)) for k in COMPONENTS}
    return Model(name=str(skill.get("name")), version=str(skill.get("version", "1")), weights=w,
                 grades=dict(skill.get("grades") or base.grades),
                 cap=float(skill.get("availability_cap", base.cap)),
                 availability_target=float(t.get("availability", base.availability_target)),
                 error_slo=float(t.get("error_slo", base.error_slo)),
                 latency_share=float(t.get("latency_share", base.latency_share)),
                 latency_targets={str(k): float(v) for k, v in (t.get("latency") or {}).items()},
                 slis={k: dict(v) for k, v in (skill.get("slis") or {}).items()},
                 min_coverage=base.min_coverage, gap_min_s=base.gap_min_s,
                 exclude=frozenset(skill.get("exclude_signals") or ()))


def _model_for(service: Optional[str], base: Model, skills: Sequence[Mapping]) -> Model:
    """The first skill naming the service wins; a ``"*"`` skill applies to the rest."""
    named = [s for s in skills if s.get("services", "*") != "*" and service in s["services"]]
    star = [s for s in skills if s.get("services", "*") == "*"]
    pick = (named or star or [None])[0]
    return apply_skill(base, pick) if pick else base


# ---------------------------------------------------------------------------------------------
# Component scores
# ---------------------------------------------------------------------------------------------

def budget_score(used: float) -> float:
    """Score for the share of an error/availability budget used in the period.

    0% used -> 100, half the budget -> 90 (still Healthy), the whole budget -> 75 (Watch),
    twice the budget -> 0; linear in between.
    """
    return float(np.interp(max(0.0, used), [0.0, 0.5, 1.0, 2.0], [100.0, 90.0, 75.0, 0.0]))


def grade(score: Optional[float], cutoffs: Mapping[str, float]) -> str:
    if score is None or not math.isfinite(score):
        return "Unknown"
    if score >= cutoffs["healthy"]:
        return "Healthy"
    if score >= cutoffs["watch"]:
        return "Watch"
    if score >= cutoffs["at_risk"]:
        return "At risk"
    return "Unhealthy"


def _nansum(a) -> float:
    return float(np.nansum(a)) if a is not None and np.size(a) else 0.0


def _wmean(v: np.ndarray, w: Optional[np.ndarray]) -> Optional[float]:
    ok = ~np.isnan(v)
    if w is not None:
        ok &= ~np.isnan(w) & (w > 0)
        if not ok.any() or w[ok].sum() <= 0:
            return None
        return float(np.sum(v[ok] * w[ok]) / np.sum(w[ok]))
    return float(np.mean(v[ok])) if ok.any() else None


def _source_of(s: Series, model: Model) -> Optional[str]:
    """request / probe / time for an availability-like series (None if not one)."""
    pin = model.slis.get("availability")
    if pin and pin.get("signal") == s.key.signal:
        return pin.get("source", "request")
    if s.meta.kind == "errors" and s.volume is not None:
        return "request"
    if s.meta.kind != "availability":
        return None
    src = s.key.label("sli_source")
    if src in ("request", "probe", "time"):
        return src
    if "probe" in s.key.signal.lower():
        return "probe"
    return "request" if s.volume is not None else "time"


def coverage(s: Series) -> float:
    """Share of the series' buckets that have a value."""
    return float(np.mean(~np.isnan(s.v))) if len(s) else 0.0


def long_gaps(s: Series, min_s: int) -> tuple[float, float]:
    """(share of the period, hours) spent in runs of missing data at least ``min_s`` long."""
    miss = np.isnan(s.v)
    if not miss.any() or len(s) == 0:
        return 0.0, 0.0
    d = np.diff(np.concatenate([[0], miss.view(np.int8), [0]]))
    st, en = np.flatnonzero(d == 1), np.flatnonzero(d == -1)
    need = max(1, int(math.ceil(min_s / s.step_s)))
    pts = int(sum(b - a for a, b in zip(st, en) if b - a >= need))
    return pts / len(s), pts * s.step_s / 3600.0


def _availability(series: list[Series], findings: list[Finding], model: Model,
                  ) -> tuple[Optional[float], Optional[str], list[str]]:
    why: list[str] = []
    pin = model.slis.get("availability")
    cands = []
    for s in series:
        src = _source_of(s, model)
        if src is None or (pin and s.key.signal != pin.get("signal")):
            continue
        cov = coverage(s)
        if cov < model.min_coverage:   # a gap is not evidence of health
            why.append(f"{s.key.signal}: only {cov:.0%} of the period has data, not used")
            continue
        cands.append((("request", "probe", "time").index(src), s.key.sort_tuple(), src, s))
    a_sli, src_name = None, None
    if cands:
        cands.sort(key=lambda c: (c[0], c[1]))
        best = cands[0][0]
        vals = []
        for _, _, src, s in [c for c in cands if c[0] == best]:
            v = np.clip(s.v, 0, None)
            if s.meta.kind == "errors":
                u = (s.meta.unit or "").lower()
                v = 1.0 - (v / 100.0 if u in ("%", "percent", "pct") else v)
            elif (s.meta.unit or "").lower() in ("%", "percent", "pct"):
                v = v / 100.0
            a = _wmean(np.clip(v, 0, 1), s.volume if src == "request" else None)
            share, hours = long_gaps(s, model.gap_min_s)
            if a is not None and share > 0:
                # a monitoring gap is not an outage: left out of good and total time alike,
                # named, and the grade is capped at Watch (see _unit)
                why.append(f"{s.key.signal}: {hours:.1f} h without data, excluded")
            vals.append(a)
        vals = [v for v in vals if v is not None]
        if vals:
            a_sli, src_name = float(min(vals)), cands[0][2]
    # data plane: traffic lost against expectation
    lost_share = None
    for s in series:
        if s.meta.kind != "traffic" or s.meta.plane != "data":
            continue
        cov = coverage(s)
        if cov < model.min_coverage:
            # missing traffic data during the period cannot be read as "nothing was lost"
            why.append(f"data-plane traffic {s.key.signal}: only {cov:.0%} of the period has "
                       "data, availability unknown")
            return None, None, why
        share, hours = long_gaps(s, model.gap_min_s)
        if share > 0:
            why.append(f"data-plane traffic {s.key.signal}: {hours:.1f} h without data, "
                       "excluded")
        served = _nansum(s.v)
        lost = 0.0
        for f in findings:
            if f.key != s.key or f.kind != "anomaly" or f.direction != "down":
                continue
            m = (s.t >= f.start) & (s.t < f.end)
            if math.isfinite(f.expected):
                lost += float(np.nansum(np.clip(f.expected - s.v[m], 0, None)))
        if served + lost > 0:
            share = lost / (served + lost)
            lost_share = share if lost_share is None else max(lost_share, share)
    if lost_share is not None:
        if lost_share > 0:
            why.append(f"traffic {lost_share:.2%} below expected (data plane)")
        keep = 1.0 - lost_share
        if a_sli is None:
            return keep, "traffic", why
        return a_sli * keep, src_name, why
    return a_sli, src_name, why


def _unit(region, service, series: list[Series], findings: list[Finding],
          model: Model) -> UnitHealth:
    series = [s for s in series if s.key.signal not in model.exclude]
    # a reshaped week (pattern shift and the windows it explains) and a chronic burn are
    # findings only: never lost traffic, lost availability or anomaly load
    findings = [f for f in findings if f.key.signal not in model.exclude
                and f.kind not in NOT_INCIDENTS and not f.explained]
    why: list[str] = []
    comp: dict[str, Optional[float]] = {c: None for c in COMPONENTS}
    a, src, w_a = _availability(series, findings, model)
    why += w_a
    missed = False
    if a is not None:
        used = (1.0 - a) / (1.0 - model.availability_target)
        comp["availability"] = budget_score(used)
        missed = a < model.availability_target
        if missed:
            why.append(f"availability {a:.3%} below the {model.availability_target:.2%} objective")

    def pinned(component: str, s: Series) -> bool:
        pin = model.slis.get(component)
        return pin is None or pin.get("signal") == s.key.signal

    # latency
    shares = []
    for s in series:
        if s.meta.kind != "latency" or not pinned("latency", s):
            continue
        ok = ~np.isnan(s.v)
        if not ok.any():
            continue
        tgt = model.latency_targets.get(s.key.signal)
        if tgt is not None:
            share = float(np.mean(s.v[ok] <= tgt))
        else:
            bad = np.zeros(len(s), dtype=bool)
            for f in findings:
                if f.key == s.key and f.kind == "anomaly" and f.direction == "up":
                    bad |= (s.t >= f.start) & (s.t < f.end)
            share = float(1.0 - np.mean(bad[ok]))
        shares.append(share)
    if shares:
        sh = min(shares)
        comp["latency"] = budget_score((1.0 - sh) / (1.0 - model.latency_share))
        if comp["latency"] < 90:
            why.append(f"latency met its target {sh:.1%} of the time")
    # errors
    burns = []
    for s in series:
        if s.meta.kind != "errors" or not pinned("errors", s):
            continue
        u = (s.meta.unit or "").lower()
        r = s.v / 100.0 if u in ("%", "percent", "pct") else s.v
        m = _wmean(r, s.volume)
        if m is not None:
            burns.append(m / (1.0 - model.error_slo))
    if burns:
        b = max(burns)
        comp["errors"] = budget_score(b)
        if comp["errors"] < 90:
            why.append(f"error budget burn {b:.2f}x")
    # saturation
    sats = []
    for s in series:
        if s.meta.kind not in ("saturation", "queue") or not pinned("saturation", s):
            continue
        u = (s.meta.unit or "").lower()
        util = s.v / 100.0 if u in ("%", "percent", "pct") else (
            s.v if u in ("ratio", "fraction", "percentunit") else None)
        sc = None
        if util is not None and np.any(~np.isnan(util)):
            p99 = float(np.nanpercentile(util, 99))
            sc = 100.0 * min(1.0, max(0.0, (1.0 - p99) / 0.3))
        rel = [f for f in findings if f.key == s.key and f.kind in ("saturation", "leak")]
        if rel:
            worst = max(f.severity for f in rel)
            sc = min(sc if sc is not None else 100.0, 100.0 - worst)
            if any(f.kind == "leak" for f in rel):
                sc = min(sc, 50.0)
        if sc is not None:
            sats.append(sc)
    if sats:
        comp["saturation"] = min(sats)
        if comp["saturation"] < 90:
            why.append("low headroom")
    # anomaly load
    load = sum(f.severity for f in findings if f.kind != "pattern_shift")
    comp["anomaly"] = max(0.0, 100.0 - 0.5 * load)
    if load:
        why.append(f"{sum(1 for f in findings if f.kind != 'pattern_shift')} finding(s)")

    traffic = _traffic(series)
    if comp["availability"] is None:
        return UnitHealth(region=region, service=service, score=None, grade="Unknown",
                          availability=None, availability_source=None,
                          availability_missed=False, components=comp, traffic=traffic,
                          model=model.ref(), why=["no availability data"] + why,
                          availability_target=model.availability_target)
    num = den = 0.0
    for c in COMPONENTS:
        if comp[c] is not None:
            num += model.weights.get(c, 0.0) * comp[c]
            den += model.weights.get(c, 0.0)
    score = num / den if den > 0 else comp["availability"]
    if missed:
        score = min(score, model.cap)
    if any(w.endswith("without data, excluded") for w in why):
        # a monitoring gap makes the period uncertain: at best Watch, never Healthy
        score = min(score, model.grades["healthy"] - 1.0)
    return UnitHealth(region=region, service=service, score=float(score),
                      grade=grade(score, model.grades), availability=a,
                      availability_source=src, availability_missed=missed, components=comp,
                      traffic=traffic, model=model.ref(), why=why,
                      availability_target=model.availability_target)


def _traffic(series: list[Series]) -> float:
    tr = [s for s in series if s.meta.kind == "traffic"]
    if tr:
        return float(sum(_nansum(s.v) for s in tr))
    vols = [s.volume for s in series if s.volume is not None]
    if vols:
        return float(max(_nansum(v) for v in vols))
    return 0.0


# ---------------------------------------------------------------------------------------------
# Roll-up
# ---------------------------------------------------------------------------------------------

def _rollup(name: str, parts: list[tuple[str, Optional[float], Optional[float], float, int]],
            cutoffs: Mapping[str, float], worst_tier0: bool, *, target: float,
            cap: float, targets: Optional[Sequence[Optional[float]]] = None) -> RollupHealth:
    """parts: (member, score, availability, traffic weight, tier). The availability cap applies
    at every level: a roll-up whose traffic-weighted availability misses its objective scores
    at most ``cap``. The objective is the traffic-weighted mean of the members' own objectives
    (``targets``, aligned with ``parts``: a health skill's target for the services it covers,
    the settings' ``target`` for everything else)."""
    tmap = {}
    if targets is not None:
        tmap = {m: (t if t is not None else target) for (m, *_), t in zip(parts, targets)}
    total = sum(max(w, 0.0) for _, _, _, w, _ in parts)
    eq = total <= 0
    known = [(m, s, a, (1.0 if eq else w), t) for m, s, a, w, t in parts if s is not None]
    unknown_w = sum((1.0 if eq else w) for _, s, _, w, _ in parts if s is None)
    known_w = sum(w for _, _, _, w, _ in known)
    members = [m for m, *_ in parts]
    if not known or unknown_w > known_w:
        return RollupHealth(name=name, score=None, grade="Unknown", availability=None,
                            traffic=total, members=members, partial=bool(known),
                            why=["more than half the traffic has no availability data"])
    if known_w <= 0:
        known = [(m, s, a, 1.0, t) for m, s, a, _, t in known]
        known_w = float(len(known))
    score = sum(s * w for _, s, _, w, _ in known) / known_w
    av = [(a, w, tmap.get(m, target)) for m, _, a, w, _ in known if a is not None]
    wsum = sum(w for _, w, _ in av)
    avail = sum(a * w for a, w, _ in av) / wsum if av and wsum > 0 else None
    goal = sum(t * w for _, w, t in av) / wsum if av and wsum > 0 else target
    worst = min(known, key=lambda k: (k[1], k[0]))
    why = []
    if worst_tier0:
        t0 = [k for k in known if k[4] == 0]
        if t0:
            w0 = min(t0, key=lambda k: (k[1], k[0]))
            if w0[1] < score:
                score = w0[1]
                why.append(f"tier-0 {w0[0]} sets the grade (worst-of)")
    if avail is not None and avail < goal and score > cap:
        score = cap
        why.append(f"availability {avail:.3%} below the {goal:.2%} objective (capped)")
    return RollupHealth(name=name, score=float(score), grade=grade(score, cutoffs),
                        availability=avail, traffic=total, members=members, worst=worst[0],
                        partial=unknown_w > 0, why=why, availability_target=goal)


def compute_units(series_list: Sequence[Series], findings: Sequence[Finding],
                  settings: Optional[VigilSettings] = None, *,
                  skills: Sequence[Mapping[str, Any]] = ()) -> tuple[list[UnitHealth], list[dict]]:
    """Score every unit (service in a region) and say which models did it. A region shard can
    call this on its own series alone; :func:`rollup` joins the shards' units (S4 fan-in, which
    then never needs the raw series)."""
    settings = settings or VigilSettings()
    for sk in skills:
        problems = validate_skill(sk)
        if problems:
            raise ValueError(f"health skill {sk.get('name')!r}: " + "; ".join(problems))
    base = standard_model(settings.health)
    units_s: dict[tuple, list[Series]] = {}
    for s in series_list:
        units_s.setdefault((s.key.region or "", s.key.service or ""), []).append(s)
    units_f: dict[tuple, list[Finding]] = {}
    for f in findings:
        units_f.setdefault((f.key.region or "", f.key.service or ""), []).append(f)
    units: list[UnitHealth] = []
    models: dict[tuple, dict] = {}
    for (reg, svc) in sorted(units_s):
        model = _model_for(svc or None, base, skills)
        models[(model.name, model.version)] = model.ref()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            units.append(_unit(reg or None, svc or None, units_s[(reg, svc)],
                               units_f.get((reg, svc), []), model))
    return units, [models[k] for k in sorted(models)]


def unit_from_dict(d: Mapping[str, Any]) -> UnitHealth:
    """A unit as :meth:`HealthReport.to_dict` wrote it (None stays None)."""
    allowed = UnitHealth.__dataclass_fields__
    return UnitHealth(**{k: v for k, v in d.items() if k in allowed})


def rollup(units: Sequence[UnitHealth], models: Sequence[Mapping[str, Any]],
           settings: Optional[VigilSettings] = None, *,
           regions: Optional[Mapping[str, RegionInfo]] = None) -> HealthReport:
    """Units -> regions -> groups -> fleet (see module doc). Units may come from several
    shards; the result is the same as :func:`compute_health` over all their series."""
    settings = settings or VigilSettings()
    base = standard_model(settings.health)
    regions = dict(regions or {})
    units = sorted(units, key=lambda u: (u.region or "", u.service or ""))
    seen: dict[tuple, dict] = {}
    for m in models:
        seen[(m.get("name"), m.get("version"))] = dict(m)
    cut = base.grades
    roll = dict(target=base.availability_target, cap=base.cap)
    by_region: dict[str, list[UnitHealth]] = {}
    for u in units:
        by_region.setdefault(u.region or "", []).append(u)
    region_rows: list[RollupHealth] = []
    for reg in sorted(by_region):
        parts = [(u.service or "", u.score, u.availability, u.traffic, 2) for u in by_region[reg]]
        r = _rollup(reg, parts, cut, worst_tier0=False, **roll,
                    targets=[u.availability_target for u in by_region[reg]])
        info = regions.get(reg)
        if info and info.traffic_weight is not None:
            r.traffic = float(info.traffic_weight)
        region_rows.append(r)
    rmap = {r.name: r for r in region_rows}
    group_names = sorted({g for info in regions.values() for g in info.groups})
    group_rows = []
    for g in group_names:
        mem = sorted(r for r, info in regions.items() if g in info.groups and r in rmap)
        if not mem:
            continue
        parts = [(r, rmap[r].score, rmap[r].availability, rmap[r].traffic, regions[r].tier)
                 for r in mem]
        group_rows.append(_rollup(g, parts, cut, worst_tier0=True, **roll,
                                  targets=[rmap[r].availability_target for r in mem]))
    fleet = _rollup("fleet", [(r.name, r.score, r.availability, r.traffic,
                               regions.get(r.name, RegionInfo()).tier) for r in region_rows],
                    cut, worst_tier0=False, **roll,
                    targets=[r.availability_target for r in region_rows])
    return HealthReport(units=list(units), regions=region_rows, groups=group_rows, fleet=fleet,
                        models=[seen[k] for k in sorted(seen, key=lambda k: (str(k[0]), str(k[1])))])


def compute_health(series_list: Sequence[Series], findings: Sequence[Finding],
                   settings: Optional[VigilSettings] = None, *,
                   regions: Optional[Mapping[str, RegionInfo]] = None,
                   skills: Sequence[Mapping[str, Any]] = ()) -> HealthReport:
    """Score every unit, then roll up to regions, groups and the fleet (see module doc).

    ``series_list``: the report-period series. ``findings``: from ``detect``. ``regions``:
    region -> RegionInfo (tier, groups, traffic weight). ``skills``: parsed health skills; a
    skill with problems (see :func:`validate_skill`) raises ``ValueError``.
    """
    units, models = compute_units(series_list, findings, settings, skills=skills)
    return rollup(units, models, settings, regions=regions)
