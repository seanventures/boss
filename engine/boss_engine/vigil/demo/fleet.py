"""The seeded demo fleet: 12 regions, 4 services, 5 weeks of 5-minute data, labelled incidents.

Deterministic: the same ``end`` and seed give the same numbers. Raw series are written as
Prometheus holds them (monotonic counters with a restart reset, cumulative histogram buckets,
gauges), so the pipeline exercises ``rate`` and ``histogram_quantile`` exactly as on a real
Prometheus.

Metrics per (region, service), labels ``region``, ``plane``, ``code``, ``le`` (+ BOSS's stamp:
``service``, ``project``, ...; and ``vigil_demo="1"`` so the floor's 7-day prune keeps them):

* ``http_requests_total{plane="data"|"control", code="2xx"|"5xx"}``  counter
* ``http_request_duration_seconds_bucket{plane="data", le=...}``   histogram (cumulative)
* ``container_memory_working_set_bytes``                           gauge

Injected incidents (all in the final week, after four clean baseline weeks), each a label:

1. nginx-edge memory leak after a release, rolling out to four regions over a day (leak);
2. checkout-api 5xx burst in one region (errors up);
3. auth-api data-plane traffic drop in one region (traffic down);
4. a FAKE drop: nginx-edge scrape gap in one region (no points; must be rejected);
5. checkout-api weekly pattern shift in one region (daily peak moves 4 h later);
6. payments-db p99 latency spike in one region.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any, Iterator, Optional

import numpy as np

STEP_S = 300
DAY = 86400
WEEK = 7 * DAY
SEED = 1674

# key, display, groups, tier, base rps (edge), utc offset hours (diurnal phase)
REGIONS: tuple[tuple[str, str, tuple[str, ...], int, float, int], ...] = (
    ("na-east-1", "North America East 1", ("Highest traffic",), 0, 2400.0, -5),
    ("na-west-1", "North America West 1", ("Highest traffic",), 0, 1900.0, -8),
    ("eu-west-1", "Europe West 1", ("Highest traffic", "EU"), 0, 2100.0, 0),
    ("eu-central-1", "Europe Central 1", ("Highest traffic", "EU"), 0, 1700.0, 1),
    ("ap-east-1", "Asia Pacific East 1", ("Highest traffic",), 0, 1500.0, 8),
    ("ap-south-1", "Asia Pacific South 1", ("Highest traffic",), 0, 1300.0, 5),
    ("sa-east-1", "South America East 1", ("Newest regions",), 2, 160.0, -3),
    ("me-central-1", "Middle East Central 1", ("Newest regions",), 2, 90.0, 4),
    ("af-south-1", "Africa South 1", ("Newest regions",), 3, 60.0, 2),
    ("na-central-1", "North America Central 1", ("All other regions",), 1, 420.0, -6),
    ("eu-north-1", "Europe North 1", ("All other regions", "EU"), 1, 380.0, 1),
    ("ap-southeast-2", "Asia Pacific Southeast 2", ("All other regions",), 1, 340.0, 10),
)

# service: share of edge traffic, control-plane share, median latency s, log-sigma, 5xx ratio,
# memory baseline bytes
SERVICES: dict[str, dict[str, float]] = {
    "nginx-edge": {"share": 1.0, "control": 0.004, "median": 0.018, "sigma": 0.55, "err": 0.0015,
                   "mem": 420e6},
    "checkout-api": {"share": 0.22, "control": 0.02, "median": 0.120, "sigma": 0.45, "err": 0.0025,
                     "mem": 900e6},
    "payments-db": {"share": 0.15, "control": 0.01, "median": 0.009, "sigma": 0.5, "err": 0.0005,
                    "mem": 6.0e9},
    "auth-api": {"share": 0.45, "control": 0.03, "median": 0.045, "sigma": 0.4, "err": 0.001,
                 "mem": 650e6},
}
CONTROL_FLOOR_RPS = 2.0
BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, math.inf)

# The demo dashboard's signal ids (vigil/demo/dashboard.json), which the labels refer to.
SIG_DATA_TRAFFIC = "data-plane-request-rate"
SIG_DATA_ERRORS = "data-plane-5xx-ratio"
SIG_DATA_P99 = "data-plane-p99-latency"
SIG_AVAIL = "data-plane-availability"
SIG_CTRL_TRAFFIC = "control-plane-request-rate"
SIG_CTRL_ERRORS = "control-plane-5xx-ratio"
SIG_MEMORY = "memory-working-set"


@dataclass
class IncidentLabel:
    id: str
    type: str               # memory_leak | error_burst | traffic_drop | scrape_gap | pattern_shift | latency_spike
    finding_kind: str       # what a detector should report (vigil Finding.kind) or "none"
    expected: str           # "detect" | "reject"
    signal: str             # signal id (demo dashboard)
    service: str
    region: str
    start: int              # epoch s
    end: int
    direction: str          # "up" | "down"
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DemoPlan:
    end: int
    weeks: int = 5
    regions: tuple[str, ...] = tuple(r[0] for r in REGIONS)
    services: tuple[str, ...] = tuple(SERVICES)
    seed: int = SEED
    labels: list[IncidentLabel] = field(default_factory=list)

    @property
    def start(self) -> int:
        return self.end - self.weeks * WEEK + STEP_S

    def grid(self) -> np.ndarray:
        return np.arange(self.start, self.end + STEP_S, STEP_S, dtype=np.int64)


def default_end(now: Optional[float] = None) -> int:
    import time

    t = int(now if now is not None else time.time())
    return t - t % STEP_S


def _region(key: str):
    for r in REGIONS:
        if r[0] == key:
            return r
    raise KeyError(key)


#: How long ago each of the newest demo regions launched (days): its `launched` label, which the
#: "Newest regions" sample fleet (launched_within 180 days) reads.
LAUNCHED_DAYS_AGO = {"sa-east-1": 150, "me-central-1": 90, "af-south-1": 40}


def regions_catalogue(now: Optional[float] = None) -> list[dict[str, Any]]:
    """The demo regions as catalogue rows (S1's regions table can import these). The groups are
    the neutral sample fleets (regions.SAMPLE_FLEETS); traffic weights are shares of the fleet;
    the newest regions carry a `launched` date label."""
    import time as _time
    from datetime import datetime, timezone

    now = _time.time() if now is None else float(now)
    total = sum(r[4] for r in REGIONS)

    def labels(key: str) -> dict[str, str]:
        if key not in LAUNCHED_DAYS_AGO:
            return {}
        at = datetime.fromtimestamp(now - LAUNCHED_DAYS_AGO[key] * DAY, tz=timezone.utc)
        return {"launched": at.date().isoformat()}

    return [{"key": k, "display_name": d, "groups": list(g), "tier": tier,
             "traffic_weight": round(rps / total, 4), "status": "active", "labels": labels(k)}
            for k, d, g, tier, rps, _tz in REGIONS]


def incident_labels(end: int, regions: tuple[str, ...] = tuple(r[0] for r in REGIONS),
                    services: tuple[str, ...] = tuple(SERVICES)) -> list[IncidentLabel]:
    """The injected incidents, anchored to ``end``; only those whose region and service are in
    the generated subset."""
    e = int(end) - int(end) % STEP_S
    release = e - 3 * DAY - 2 * 3600
    rollout = [("na-east-1", 0), ("eu-west-1", 6 * 3600), ("ap-south-1", 12 * 3600),
               ("sa-east-1", 22 * 3600)]
    out = []
    for i, (reg, delay) in enumerate(rollout):
        out.append(IncidentLabel(
            id=f"leak-{reg}", type="memory_leak", finding_kind="leak", expected="detect",
            signal=SIG_MEMORY, service="nginx-edge", region=reg, start=release + delay, end=e,
            direction="up", note=f"release r2026.12 reached {reg} (wave {i + 1}); memory grows "
                                 "~1.6%/h until the end"))
    burst = e - DAY - 7 * 3600
    out.append(IncidentLabel(
        id="checkout-5xx-eu-central-1", type="error_burst", finding_kind="anomaly",
        expected="detect", signal=SIG_DATA_ERRORS, service="checkout-api", region="eu-central-1",
        start=burst, end=burst + 40 * 60, direction="up",
        note="5xx ratio ~8% for 40 minutes (bad config push, rolled back)"))
    drop = e - 4 * DAY - 3 * 3600
    out.append(IncidentLabel(
        id="auth-traffic-drop-ap-east-1", type="traffic_drop", finding_kind="anomaly",
        expected="detect", signal=SIG_DATA_TRAFFIC, service="auth-api", region="ap-east-1",
        start=drop, end=drop + 90 * 60, direction="down",
        note="data-plane requests fall to ~35% for 90 minutes (upstream DNS issue)"))
    gap = e - 2 * DAY - 5 * 3600
    out.append(IncidentLabel(
        id="edge-scrape-gap-na-west-1", type="scrape_gap", finding_kind="none", expected="reject",
        signal=SIG_DATA_TRAFFIC, service="nginx-edge", region="na-west-1", start=gap,
        end=gap + 30 * 60, direction="down",
        note="no samples for 30 minutes (scraper restart): an apparent drop that is missing data, "
             "not lost traffic; must not be reported as an anomaly"))
    shift = e - 7 * DAY
    out.append(IncidentLabel(
        id="checkout-pattern-shift-eu-north-1", type="pattern_shift", finding_kind="pattern_shift",
        expected="detect", signal=SIG_DATA_TRAFFIC, service="checkout-api", region="eu-north-1",
        start=shift, end=e, direction="up",
        note="the daily peak moves 4 hours later for the whole final week (a batch job moved)"))
    spike = e - 5 * DAY - 9 * 3600
    out.append(IncidentLabel(
        id="payments-p99-na-east-1", type="latency_spike", finding_kind="anomaly",
        expected="detect", signal=SIG_DATA_P99, service="payments-db", region="na-east-1",
        start=spike, end=spike + 45 * 60, direction="up",
        note="p99 query latency rises from ~40 ms to ~0.4 s for 45 minutes (lock contention)"))
    return [lab for lab in out if lab.region in regions and lab.service in services]


#: SHORT 5xx BLIPS beside the burst (P1 acceptance B2): the noise profile visibly matters on
#: the demo. ``(offset from the burst's start in s, minutes, 5xx ratio)``. Read through the
#: dashboard's rate() over $__rate_interval (20 minutes on 5-minute data), the 10-minute blip
#: stays past the Sev3 line (1%) for 3 points (Balanced and Sensitive report it, Strict's
#: 4 of 5 does not), and the 15-minute one for 2 points (only Sensitive's 2 of 3).
ERROR_BLIPS: tuple[tuple[int, int, float], ...] = (
    (-2 * DAY, 10, 0.0225),
    (-2 * DAY + 6 * 3600, 15, 0.015),
)


def blip_windows(lab: "IncidentLabel") -> list[tuple[int, int, float]]:
    """The blips an error burst brings, as (start, end, 5xx ratio)."""
    return [(lab.start + off, lab.start + off + mins * 60, ratio)
            for off, mins, ratio in ERROR_BLIPS]


def secondary_labels(labels: list[IncidentLabel]) -> list[IncidentLabel]:
    """What each injected incident ALSO moves, by how the generator builds the series: real
    consequences a good report may show, folded into the incident's problem. A finding there is
    a true positive; none is required (recall counts the primary labels only).

    - a data-plane traffic drop or a pattern shift moves the control plane's traffic too (it is
      a share of the same traffic);
    - a 5xx burst is an availability drop (availability = 1 - the 5xx ratio), and it brings
      two short blips (``ERROR_BLIPS``) that only the more sensitive noise profiles report;
    - a scrape gap empties every series of the service in that region, so every finding there
      must be rejected, like the primary one.
    """
    out: list[IncidentLabel] = []
    for lab in labels:
        also: list[tuple[str, str]] = []
        if lab.type in ("traffic_drop", "pattern_shift"):
            also = [(SIG_CTRL_TRAFFIC, lab.finding_kind)]
        elif lab.type == "error_burst":
            also = [(SIG_AVAIL, "anomaly")]
        elif lab.type == "scrape_gap":
            also = [(sig, "none") for sig in (SIG_DATA_ERRORS, SIG_DATA_P99, SIG_AVAIL,
                                               SIG_CTRL_TRAFFIC, SIG_CTRL_ERRORS, SIG_MEMORY)]
        if lab.type == "error_burst":
            for i, (a, b, _ratio) in enumerate(blip_windows(lab)):
                for sig in (SIG_DATA_ERRORS, SIG_AVAIL):
                    out.append(IncidentLabel(
                        id=f"{lab.id}:blip{i + 1}:{sig}", type=lab.type, finding_kind="threshold",
                        expected="detect", signal=sig, service=lab.service, region=lab.region,
                        start=a, end=b, direction="down" if sig == SIG_AVAIL else "up",
                        note=f"short 5xx blip {i + 1} beside {lab.id}"))
        for sig, kind in also:
            out.append(IncidentLabel(
                id=f"{lab.id}:{sig}", type=lab.type, finding_kind=kind, expected=lab.expected,
                signal=sig, service=lab.service, region=lab.region, start=lab.start, end=lab.end,
                direction="down" if sig == SIG_AVAIL else lab.direction,
                note=f"secondary effect of {lab.id}"))
    return out


def plan(end: Optional[int] = None, *, weeks: int = 5, regions: Optional[tuple[str, ...]] = None,
         services: Optional[tuple[str, ...]] = None, seed: int = SEED) -> DemoPlan:
    end = default_end() if end is None else int(end) - int(end) % STEP_S
    regs = tuple(regions or (r[0] for r in REGIONS))
    svcs = tuple(services or SERVICES)
    for r in regs:
        _region(r)
    for s in svcs:
        if s not in SERVICES:
            raise KeyError(s)
    return DemoPlan(end=end, weeks=int(weeks), regions=regs, services=svcs, seed=seed,
                    labels=incident_labels(end, regs, svcs))


# --------------------------------------------------------------------------- #
# Generation
# --------------------------------------------------------------------------- #


def _diurnal(t: np.ndarray, tz_h: int, peak_shift_h: np.ndarray) -> np.ndarray:
    """Daily + weekly seasonality: a peak at 14:00 local, a night trough, weekends at ~70%."""
    local = (t + tz_h * 3600) % DAY / 3600.0
    hour = (local - peak_shift_h) % 24
    daily = 0.62 + 0.38 * np.cos((hour - 14.0) / 24.0 * 2 * np.pi)
    dow = ((t + tz_h * 3600) // DAY + 3) % 7      # 1970-01-01 was a Thursday -> 0 = Monday
    weekly = np.where(dow >= 5, 0.7, 1.0)
    return daily * weekly


def _lognorm_cdf(x: float, median: np.ndarray, sigma: np.ndarray) -> np.ndarray:
    if math.isinf(x):
        return np.ones_like(median)
    z = (np.log(x) - np.log(median)) / (sigma * math.sqrt(2))
    return 0.5 * (1 + _erf(z))


def _erf(z: np.ndarray) -> np.ndarray:
    # Abramowitz-Stegun 7.1.26 (|error| < 1.5e-7): numpy has no erf and scipy is not needed here.
    s = np.sign(z)
    a = np.abs(z)
    t = 1.0 / (1.0 + 0.3275911 * a)
    y = 1 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496735) * t
             + 0.254829592) * t * np.exp(-a * a)
    return s * y


@dataclass
class RawSeries:
    name: str
    labels: dict[str, str]
    t: np.ndarray        # epoch s
    v: np.ndarray        # NaN = no sample (scrape gap)


def _window(t: np.ndarray, start: int, end: int) -> np.ndarray:
    return (t >= start) & (t < end)


def generate(p: DemoPlan, region: str, service: str) -> list[RawSeries]:
    """The raw series of one (region, service)."""
    key, _disp, _groups, _tier, edge_rps, tz = _region(region)
    cfg = SERVICES[service]
    rng = np.random.default_rng(_seed_for(p.seed, region, service))
    t = p.grid()
    n = len(t)
    labs = [lab for lab in p.labels if lab.region == region and lab.service == service]

    peak_shift = np.zeros(n)
    for lab in labs:
        if lab.type == "pattern_shift":
            peak_shift[_window(t, lab.start, lab.end)] = 4.0
    season = _diurnal(t, tz, peak_shift)
    trend = 1.0 + 0.02 * (t - t[0]) / (p.weeks * WEEK)          # slow organic growth
    rps = edge_rps * cfg["share"] * season * trend
    rps = rps * (1 + rng.normal(0, 0.03, n))
    for lab in labs:
        if lab.type == "traffic_drop":
            rps[_window(t, lab.start, lab.end)] *= 0.35
    rps = np.clip(rps, 0.01, None)
    # The control plane (management API) is a small share of traffic, but never a trickle: a
    # real one serves at least a few requests a second (health checks, config reads, operators),
    # so its 5xx ratio is a rate over hundreds of requests, not over a handful.
    ctrl_rps = np.clip(rps * cfg["control"], CONTROL_FLOOR_RPS, None) * \
        (1 + rng.normal(0, 0.08, n))
    ctrl_rps = np.clip(ctrl_rps, 0.001, None)

    err = np.full(n, cfg["err"]) * (1 + rng.normal(0, 0.25, n)).clip(0.2)
    for lab in labs:
        if lab.type == "error_burst":
            err[_window(t, lab.start, lab.end)] = 0.08
            for a, b, ratio in blip_windows(lab):
                err[_window(t, a, b)] = ratio
    # Its normal error rate is the service's own, within its objective: a control plane that
    # burned its error budget five-fold all the time would page every hour of every week.
    ctrl_err = np.full(n, cfg["err"]) * (1 + rng.normal(0, 0.3, n)).clip(0.2)

    # Per-5-minute counts (Poisson), then cumulative counters with a restart reset on release.
    def counts(rate: np.ndarray) -> np.ndarray:
        return rng.poisson(rate * STEP_S).astype(np.float64)

    ok = counts(rps * (1 - err))
    bad = counts(rps * err)
    cok = counts(ctrl_rps * (1 - ctrl_err))
    cbad = counts(ctrl_rps * ctrl_err)

    reset_at = None
    for lab in labs:
        if lab.type == "memory_leak":
            reset_at = int(np.searchsorted(t, lab.start))

    def counter(per_bucket: np.ndarray, base: float) -> np.ndarray:
        c = base + np.cumsum(per_bucket)
        if reset_at is not None and 0 < reset_at < n:
            c[reset_at:] = np.cumsum(per_bucket[reset_at:])     # process restart on deploy
        return c

    base = float(rng.integers(10_000, 1_000_000))
    out = [
        RawSeries("http_requests_total", {"region": key, "plane": "data", "code": "2xx"}, t, counter(ok, base)),
        RawSeries("http_requests_total", {"region": key, "plane": "data", "code": "5xx"}, t, counter(bad, base / 500)),
        RawSeries("http_requests_total", {"region": key, "plane": "control", "code": "2xx"}, t, counter(cok, base / 100)),
        RawSeries("http_requests_total", {"region": key, "plane": "control", "code": "5xx"}, t, counter(cbad, base / 10_000)),
    ]

    # Latency histogram (data plane), cumulative buckets.
    median = np.full(n, cfg["median"]) * (1 + 0.15 * (season - 0.62))   # a little busier = slower
    sigma = np.full(n, cfg["sigma"])
    for lab in labs:
        if lab.type == "latency_spike":
            w = _window(t, lab.start, lab.end)
            median[w] *= 6.0
            sigma[w] = 0.75
    total = ok + bad
    for le in BUCKETS:
        frac = _lognorm_cdf(le, median, sigma)
        per = np.floor(total * frac)
        le_s = "+Inf" if math.isinf(le) else f"{le:g}"
        out.append(RawSeries("http_request_duration_seconds_bucket",
                             {"region": key, "plane": "data", "le": le_s}, t, counter(per, 0.0)))

    # Memory gauge, leak after the release reached this region.
    mem = cfg["mem"] * (1 + 0.04 * (season - 0.62)) * (1 + rng.normal(0, 0.004, n))
    for lab in labs:
        if lab.type == "memory_leak":
            w = t >= lab.start
            hours = (t[w] - lab.start) / 3600.0
            mem[w] = mem[w] * (1 + 0.016 * hours)
    out.append(RawSeries("container_memory_working_set_bytes", {"region": key}, t, mem))

    # Scrape gap: no samples at all for this (region, service) in the window.
    for lab in labs:
        if lab.type == "scrape_gap":
            w = _window(t, lab.start, lab.end)
            for s in out:
                s.v = s.v.copy()
                s.v[w] = np.nan
    return out


def _seed_for(seed: int, region: str, service: str) -> list[int]:
    """A stable per-(region, service) seed (Python's hash() is salted per process)."""
    import hashlib

    h = hashlib.sha256(f"{seed}:{region}:{service}".encode()).digest()
    return [seed, int.from_bytes(h[:4], "big"), int.from_bytes(h[4:8], "big")]


def iter_fleet(p: DemoPlan) -> Iterator[tuple[str, str, list[RawSeries]]]:
    for r in p.regions:
        for s in p.services:
            yield r, s, generate(p, r, s)


def change_events(end: int) -> list[dict[str, Any]]:
    """The demo fleet's own change feed — what a customer's CI deploy events would say about the
    injected incidents: release r2026.12 of nginx-edge rolling out region by region (the leak),
    and checkout-api's config push (the 5xx burst, rolled back). ``vigil.changes`` reads it for
    a task on the demo floor, so the validator and root cause see the change that caused each
    problem. The traffic drop, the pattern shift and the latency spike have no change: their
    causes (DNS, a moved batch job, lock contention) are not deploys."""
    out = []
    for lab in incident_labels(end):
        if lab.type == "memory_leak":
            out.append({"kind": "release", "at": int(lab.start), "service": lab.service,
                        "region": lab.region, "ref": f"r2026.12/{lab.region}",
                        "title": f"nginx-edge release r2026.12 rolled out to {lab.region}",
                        "source": "demo:ci"})
        elif lab.type == "error_burst":
            out.append({"kind": "deploy", "at": int(lab.start) - 120, "service": lab.service,
                        "region": lab.region, "ref": f"cfg-push/{lab.region}",
                        "title": f"checkout-api config push to {lab.region}",
                        "source": "demo:ci"})
            out.append({"kind": "deploy", "at": int(lab.end), "service": lab.service,
                        "region": lab.region, "ref": f"cfg-rollback/{lab.region}",
                        "title": f"checkout-api config push rolled back in {lab.region}",
                        "source": "demo:ci"})
    return out
