"""Vigil settings: which detectors run, how sensitive they are, and how health is scored.

Three layers merge, most specific last:

1. **Org defaults** (``VigilSettings()`` or the org's stored JSON),
2. **task overrides** (any subset of the same JSON shape), via :meth:`VigilSettings.merged`,
3. **per-series overrides** (detector fields and sensitivity only), listed in
   ``series_overrides`` and applied by :meth:`VigilSettings.resolve`.

Region tiers then adjust sensitivity and minimum duration (tier 0 is watched more closely).
Precedence for the minimum duration: a per-series ``min_dur_s`` wins; then an explicitly set
``min_dur_s`` (org or task, anything other than the 15-minute default); then the region tier's
default; then 15 minutes. Tier sensitivity multiplies the knob (relative to 4); a per-series
sensitivity replaces it. On/off switches must be real booleans: the string ``"false"`` is
rejected rather than read as true.

``timezone`` is the task's default timezone for regions that do not set their own.

Nothing here touches a database: settings go in and out as plain JSON-able dicts
(:meth:`VigilSettings.to_dict` / :meth:`VigilSettings.from_dict`). Every parameter carries a
plain-words description in :data:`PARAMS` so the settings screen can show it to customers.
"""
from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from typing import TYPE_CHECKING

from .kinds import KINDS

if TYPE_CHECKING:  # numpy-free at import: settings load at API boot (vigil.kinds)
    from .series import SeriesKey

DEFAULT_SENSITIVITY = 4.0
SENSITIVITY_MIN, SENSITIVITY_MAX = 0.1, 10.0
ENSEMBLE_RULES = ("primary+1", "any", "majority")


class SettingsError(ValueError):
    """Settings failed validation. ``problems`` lists every ``path: message`` found."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("invalid Vigil settings:\n  - " + "\n  - ".join(self.problems))


@dataclass(frozen=True)
class ParamSpec:
    """One tunable detector parameter: its default, allowed range, unit and meaning."""
    default: float
    lo: float
    hi: float
    unit: str
    doc: str
    integer: bool = False


# Every detector, its parameters and what they mean. The settings screen renders these docs.
PARAMS: dict[str, dict[str, ParamSpec]] = {
    "baseline_how": {
        "weeks": ParamSpec(4, 1, 8, "weeks", "How many previous weeks form the normal range. Each "
                           "point is compared with the same time of week in these weeks; the "
                           "median across weeks tolerates one bad or holiday week.", True),
        "smooth_s": ParamSpec(900, 0, 3600, "seconds", "Rolling-median smoothing applied to the "
                              "baseline weeks so one odd sample there does not move the normal "
                              "range."),
        "z_open": ParamSpec(4, 1, 20, "robust z", "How far outside the normal range (in robust "
                            "standard deviations) a point must be to open an anomaly window. "
                            "Scaled by sensitivity."),
        "z_hold": ParamSpec(2, 0.5, 20, "robust z", "Once a window is open, it stays open while "
                            "points are at least this far out. Scaled by sensitivity."),
        "min_dur_s": ParamSpec(900, 0, 86400, "seconds", "Windows shorter than this are dropped "
                               "as blips."),
        "merge_gap_s": ParamSpec(600, 0, 7200, "seconds", "Two windows closer than this are "
                                 "merged into one."),
        "spread_floor_rel": ParamSpec(0.05, 0, 1, "fraction", "The normal spread is never taken "
                                      "as smaller than this fraction of the expected value, so a "
                                      "very steady series does not alarm on tiny wiggles."),
        "abs_floor": ParamSpec(0, 0, 1e12, "signal unit", "The normal spread is never smaller "
                               "than this absolute amount (in the signal's own unit)."),
    },
    "mstl": {
        "min_history_days": ParamSpec(14, 7, 60, "days", "Seasonal decomposition (daily and "
                                      "weekly cycles plus trend) runs only with at least this "
                                      "much history; it is the second opinion beside the "
                                      "same-time-of-week baseline.", True),
        "z": ParamSpec(4, 1, 20, "robust z", "How far the leftover (after removing the daily "
                       "and weekly cycles and the trend) must be to vote. Scaled by "
                       "sensitivity."),
    },
    "cusum": {
        "k": ParamSpec(0.5, 0, 5, "robust z", "Allowance: deviations smaller than this are "
                       "treated as noise and do not accumulate. 0.5 targets a shift of one "
                       "standard deviation."),
        "h": ParamSpec(5, 1, 50, "robust z", "Decision level: the accumulated deviation must "
                       "pass this to signal a sustained shift or drift. Scaled by sensitivity."),
        "drift_min_dur_s": ParamSpec(7200, 0, 7 * 86400, "seconds", "A shift found only by "
                                     "accumulation counts as a drift when it stays above the "
                                     "decision level at least this long."),
    },
    "pelt": {
        "penalty_mult": ParamSpec(3, 0.5, 20, "x log n", "Change-point penalty (times log of "
                                  "the number of points). Higher means fewer, surer change "
                                  "points. Used to sharpen where a window starts and ends."),
        "pad_s": ParamSpec(3600, 0, 86400, "seconds", "How much data around a window is "
                           "searched for its exact start and end."),
        "max_shift_s": ParamSpec(1800, 0, 86400, "seconds", "A refined start or end may move at "
                                 "most this far from the first estimate."),
    },
    "counts": {
        "ratio": ParamSpec(0.8, 0.01, 0.99, "fraction", "Counts are flagged when they fall "
                           "below this share of the expected count (or rise above its "
                           "inverse, e.g. 1.25x for 0.8), and the shortfall is also "
                           "statistically clear (p_max)."),
        "p_max": ParamSpec(1e-4, 1e-12, 0.05, "probability", "How unlikely the observed count "
                           "must be under the expected rate (Poisson / negative binomial). "
                           "Scaled by sensitivity."),
        "min_expected": ParamSpec(20, 1, 10000, "count", "Buckets are combined until at least "
                                  "this many events are expected, so quiet series are tested "
                                  "fairly."),
        "zero_min_dur_s": ParamSpec(900, 0, 86400, "seconds", "Hard rule: traffic at exactly "
                                    "zero this long, when the same time last week or yesterday "
                                    "had traffic, is always reported."),
    },
    "latency": {
        "min_rel": ParamSpec(0.2, 0, 10, "fraction", "Latency must be at least this much above "
                             "normal (0.2 = +20%) to count."),
        "abs_floor_ms": ParamSpec(25, 0, 60000, "ms", "...and at least this many milliseconds "
                                  "above normal (doubled for p99 and above)."),
        "min_volume_p95": ParamSpec(50, 0, 1e9, "requests", "Buckets with fewer requests than "
                                    "this are ignored for p95 (a percentile of a handful of "
                                    "requests is noise)."),
        "min_volume_p99": ParamSpec(200, 0, 1e9, "requests", "The same for p99 and above."),
    },
    "errors": {
        "min_pp": ParamSpec(0.5, 0, 100, "percentage points", "The error rate must rise by at "
                            "least this many percentage points..."),
        "min_ratio": ParamSpec(2, 1, 1000, "x", "...and to at least this multiple of normal."),
        "p_max": ParamSpec(1e-4, 1e-12, 0.05, "probability", "How unlikely the error count must "
                           "be given the normal error rate (binomial test). Scaled by "
                           "sensitivity."),
        "slo": ParamSpec(0.999, 0.5, 0.99999, "fraction", "The success objective used for "
                         "error-budget burn rate (0.999 = 99.9%)."),
    },
    "saturation": {
        "limit": ParamSpec(0.9, 0.1, 1.0, "fraction of capacity", "Hard rule: utilisation at or "
                           "above this share of capacity is reported."),
        "throttle": ParamSpec(0.25, 0.01, 1.0, "fraction", "Hard rule: a throttling ratio at or "
                              "above this is reported."),
        "min_dur_s": ParamSpec(900, 0, 86400, "seconds", "How long the limit must be exceeded."),
    },
    "leak": {
        "ttl_days": ParamSpec(7, 0.5, 90, "days", "A steady rise that would hit the limit "
                              "within this many days is reported."),
        "min_growth_per_day": ParamSpec(0.1, 0, 10, "fraction per day", "Without a known "
                                        "limit, the rise must be at least this fast "
                                        "(0.1 = 10% of the level per day)."),
        "p_max": ParamSpec(1e-4, 1e-12, 0.05, "probability", "How sure the upward trend must be "
                           "(Mann-Kendall test)."),
    },
    "pattern": {
        "corr": ParamSpec(0.8, 0, 1, "correlation", "This week's hour-of-week shape is compared "
                          "with the usual shape; a correlation below this is a change..."),
        "shift": ParamSpec(0.25, 0, 10, "fraction", "...when the typical hour also moved by at "
                           "least this share. Reported as a pattern shift, never an incident."),
        "balance_tol": ParamSpec(0.05, 0, 0.5, "fraction", "A reshaped week explains its "
                                 "traffic drops only when it is balanced: the traffic missing "
                                 "from some hours turned up in others, so the week's total is "
                                 "within this share of normal. Otherwise the drops are lost "
                                 "users and stay incidents."),
    },
    "peers": {
        "z": ParamSpec(4, 1, 20, "robust z", "A region is an outlier when it is this many robust "
                       "standard deviations away from the other regions in its group at the "
                       "same moment. Scaled by sensitivity."),
        "min_peers": ParamSpec(3, 3, 1000, "regions", "Peer comparison needs at least this many "
                               "regions with data in the group. With only 3 or 4 the z threshold "
                               "is raised (x1.5 and x1.25), because the spread of so few is "
                               "itself uncertain.", True),
    },
}

DETECTORS: tuple[str, ...] = tuple(PARAMS)

DETECTOR_DOCS: dict[str, str] = {
    "baseline_how": "Same time of week, previous weeks: the median of the same 5 minutes in the "
                    "last N weeks is the expected value and their spread the normal range.",
    "mstl": "Seasonal decomposition: removes the daily and weekly cycles and the trend, then "
            "looks for what is left over.",
    "cusum": "Accumulated deviation: catches small but sustained shifts and slow drifts.",
    "pelt": "Change points: pins down exactly when a window started and ended.",
    "counts": "Count test: is this many requests (or log lines) plausible at the expected "
              "rate? Handles quiet series and traffic drops.",
    "latency": "Latency: compares on a log scale, upward only, with relative and absolute "
               "floors and a minimum number of requests.",
    "errors": "Errors: binomial test of errors against the normal error rate, with floors and "
              "error-budget burn rate.",
    "saturation": "Saturation: hard limits on utilisation and throttling.",
    "leak": "Leak: a steady upward trend (Theil-Sen slope, Mann-Kendall test) and time to "
            "limit.",
    "pattern": "Weekly pattern: compares this week's hour-of-week shape with the usual one.",
    "peers": "Peers: compares each region with the other regions in its group at the same "
             "moment.",
}

# Which detectors run for each signal kind by default, and which are primary. Traffic has two
# co-primaries: the count test (clear for big drops and quiet series) and the same-time-of-week
# baseline (clear for moderate, sustained changes such as x0.7 after a deploy).
KIND_DETECTORS: dict[str, tuple[str, ...]] = {
    "latency": ("latency", "mstl", "cusum", "pelt", "pattern", "peers"),
    "errors": ("errors", "baseline_how", "cusum", "pelt", "peers"),
    "traffic": ("counts", "baseline_how", "mstl", "cusum", "pelt", "pattern", "peers"),
    "availability": ("baseline_how", "cusum", "pelt", "peers"),
    "saturation": ("baseline_how", "saturation", "leak", "cusum", "pelt", "peers"),
    "queue": ("baseline_how", "saturation", "leak", "cusum", "pelt", "peers"),
    "business": ("baseline_how", "counts", "mstl", "cusum", "pelt", "pattern", "peers"),
    "other": ("baseline_how", "cusum", "pelt", "peers"),
}
KIND_PRIMARY: dict[str, tuple[str, ...]] = {"latency": ("latency",), "errors": ("errors",),
                                            "traffic": ("counts", "baseline_how")}

DEFAULT_TIERS: dict[int, dict[str, float]] = {
    0: {"sensitivity": 5.0, "min_dur_s": 600},
    1: {"sensitivity": 4.5, "min_dur_s": 900},
    2: {"sensitivity": 4.0, "min_dur_s": 900},
    3: {"sensitivity": 3.0, "min_dur_s": 1800},
}


def default_params(detector: str) -> dict[str, float]:
    return {name: spec.default for name, spec in PARAMS[detector].items()}


def z_scale(sensitivity: float) -> float:
    """Multiplier on every z threshold for a sensitivity: ``sqrt(4 / sensitivity)``.

    The default 4 leaves thresholds as configured. 8 lowers them by about 30% (more findings),
    2 raises them by about 40% (fewer). The square root keeps the 0.1-10 range usable.
    """
    s = min(max(float(sensitivity), SENSITIVITY_MIN), SENSITIVITY_MAX)
    return math.sqrt(DEFAULT_SENSITIVITY / s)


@dataclass
class DetectorConfig:
    """One detector for one signal kind: on or off, and its parameters. ``set`` names the
    parameters someone set (org or task), even to the default value: those win over noise
    profiles and tier defaults; the rest follow them."""
    enabled: bool = True
    params: dict[str, float] = field(default_factory=dict)
    set: frozenset = frozenset()

    def to_dict(self) -> dict:
        return {"enabled": self.enabled, "params": dict(sorted(self.params.items())),
                "set": sorted(self.set)}


def _default_detectors() -> dict[str, dict[str, DetectorConfig]]:
    out: dict[str, dict[str, DetectorConfig]] = {}
    for kind in KINDS:
        on = set(KIND_DETECTORS[kind])
        out[kind] = {d: DetectorConfig(enabled=d in on, params=default_params(d))
                     for d in DETECTORS}
    return out


@dataclass
class HealthSettings:
    """The standard health model's knobs (DESIGN 6.1)."""
    weights: dict[str, float] = field(default_factory=lambda: {
        "availability": 0.5, "latency": 0.2, "errors": 0.15, "saturation": 0.1, "anomaly": 0.05})
    grades: dict[str, float] = field(default_factory=lambda: {
        "healthy": 90, "watch": 75, "at_risk": 60})
    availability_cap: float = 69
    availability_target: float = 0.999
    error_slo: float = 0.999
    latency_share_target: float = 0.99
    # Below this share of the period present, an availability SLI (or a data-plane traffic
    # series) is not trusted and availability, and so the grade, is Unknown.
    min_coverage: float = 0.8
    # A run of missing data at least this long in an availability or data-plane series is
    # unknown time and is not counted as available.
    gap_min_s: int = 3600


#: The engine Vigil's agents run on when the org chose none: a registered harness name
#: (services.harness_registry). Set on its own, apart from BOSS's global model routing.
DEFAULT_AGENT_ENGINE = "claude_code"
#: Retention can never be set above this, by any org (BUILD decision 5).
RETENTION_HARD_MAX_DAYS = 90
#: for_each runs at most this many items at once (services.workflows.FOR_EACH_MAX_CONCURRENCY).
PARALLELISM_HARD_MAX = 20


@dataclass
class ValidatorSettings:
    """The validator agent: which engine and model adjudicate disagreements (BUILD decision 8).
    An empty model means the engine's own default. ``adjudicate`` off marks disagreements
    inconclusive with no model call."""
    engine: str = DEFAULT_AGENT_ENGINE
    model: str = ""
    adjudicate: bool = True
    #: What one run may spend on validator agents (v1.5.3). Findings the budget does not reach
    #: are labelled "not agent-checked" in the report.
    budget_usd: float = 1.0


@dataclass
class RootCauseSettings:
    """The root-cause agent, set separately from the validator and from BOSS's routing (the
    customer may run root cause on Codex with a chosen model, BUILD decision 8)."""
    engine: str = DEFAULT_AGENT_ENGINE
    model: str = ""
    #: The model-written weekly review (weekly_analysis.py): analysis, not detection. It spends
    #: tokens on every weekly run; ``analyze_previews`` (off by default) adds it to previews.
    weekly_analysis: bool = True
    analyze_previews: bool = False
    auto_severity: float = 80
    max_per_run: int = 3
    budget_usd: float = 5.0


@dataclass
class ImpactSettings:
    """Customer impact (S5, ``vigil/impact.py``): tickets opened in a problem's window plus
    ``follow_s`` are matched on time AND one of service/component/label/CI, region, or the
    error signature. ``embedding_similarity`` (off by default) adds a cheap local text
    similarity between a ticket's title and the problem's log templates; ``spike_factor`` is how
    many times its usual hourly rate makes an unmatched burst of tickets worth reporting."""
    follow_s: int = 86400
    min_score: float = 0.5
    embedding_similarity: bool = False
    spike_factor: float = 3.0
    max_tickets: int = 500


#: Words that make a Grafana annotation a planned-maintenance window, and a deploy or release.
DEFAULT_MAINTENANCE_WORDS = ["maintenance", "change window", "deploy window"]
DEFAULT_DEPLOY_WORDS = ["deploy", "release"]


@dataclass
class AnnotationSettings:
    """Grafana annotations (``vigil/annotations.py``). An annotation whose tags or text hold one
    of ``maintenance_words`` is a planned-maintenance window: findings inside it on its scope
    are context, never a problem. One holding a ``deploy_words`` word is change evidence for
    root cause; it never suppresses anything. Matching ignores case."""
    enabled: bool = True
    maintenance_words: list = field(default_factory=lambda: list(DEFAULT_MAINTENANCE_WORDS))
    deploy_words: list = field(default_factory=lambda: list(DEFAULT_DEPLOY_WORDS))


@dataclass
class RetentionSettings:
    default_days: int = 21
    ceiling_days: int = 90


@dataclass
class ParallelismSettings:
    cap: int = 12
    cpu_reserve: int = 1
    #: How many Vigil agent runs (validator, root cause, skill author) each ENGINE runs at once,
    #: install-wide: ``{"codex": 1, "claude_code": 1}``. An engine not named gets
    #: ``AGENT_SLOTS_CLI`` when it is a CLI engine (one signed-in account: parallel sessions hit
    #: its rate limit, #549 re-test) and ``AGENT_SLOTS_API`` otherwise.
    agent_slots: dict[str, int] = field(default_factory=dict)


#: Engines that run as one signed-in CLI account.
CLI_ENGINES = frozenset({"codex", "claude_code", "claude", "cursor", "gemini_cli", "opencode"})
AGENT_SLOTS_CLI = 1
AGENT_SLOTS_API = 4
AGENT_SLOTS_MAX = 16


def agent_slots(settings: "VigilSettings", engine: str) -> int:
    """How many Vigil agent runs ``engine`` runs at once, install-wide (see agent_slots)."""
    name = str(engine or "").strip().lower()
    got = (settings.parallelism.agent_slots or {}).get(name)
    if isinstance(got, int) and not isinstance(got, bool) and 1 <= got <= AGENT_SLOTS_MAX:
        return got
    return AGENT_SLOTS_CLI if name in CLI_ENGINES else AGENT_SLOTS_API


@dataclass
class SourceSettings:
    """Where metric sources may point (BOSSAPP-1676). Hosts (``prometheus.example.com``,
    ``*.metrics.example.com``) or IP networks (``10.20.0.0/16``) the org allows, on top of the
    operator's BOSS_CREDENTIAL_HOSTS. A source URL whose host is on neither is refused."""
    allowed_hosts: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class NoiseProfile:
    """How sustained a deviation must be before Vigil reports it (DESIGN-team-packs §7)."""
    n: int              # at least this many points past the line...
    m: int              # ...within this many consecutive points
    min_dur_s: int      # minimum window length
    z: float            # the statistical detectors' opening threshold
    doc: str


#: Noise profiles. ``balanced`` is today's behaviour.
NOISE_PROFILES: dict[str, NoiseProfile] = {
    "strict": NoiseProfile(4, 5, 1500, 5.0, "Fewest findings: a deviation must hold for 4 of 5 "
                           "consecutive 5-minute points, last at least 25 minutes, and open at "
                           "z 5. For noisy signals or teams that only want the clear cases."),
    "balanced": NoiseProfile(3, 4, 900, 4.0, "The default: 3 of 4 consecutive points (about 15 "
                             "minutes) past the line, at least 15 minutes long, opening at z 4. "
                             "A 1-minute spike never qualifies."),
    "sensitive": NoiseProfile(2, 3, 600, 3.0, "Most findings: 2 of 3 consecutive points, at "
                              "least 10 minutes, opening at z 3. For critical signals where an "
                              "early, shorter deviation matters."),
}
DEFAULT_NOISE_PROFILE = "balanced"


@dataclass
class NoiseSettings:
    """Which noise profile applies (org default, per task; per signal via series_overrides)."""
    profile: str = DEFAULT_NOISE_PROFILE


@dataclass
class GroupSettings:
    """Problem grouping: findings within ``tau_s`` of each other may join one problem."""
    tau_s: int = 600
    ongoing_gap_s: int = 3600
    match_jaccard: float = 0.5


@dataclass
class ResolvedSettings:
    """Everything one series' detection needs, with all layers applied."""
    kind: str
    detectors: dict[str, dict[str, float]]   # enabled detectors only -> params
    primaries: tuple[str, ...]
    sensitivity: float
    z_scale: float
    min_dur_s: int
    fdr_q: float
    ensemble: str
    hard_rules: bool
    params: dict[str, dict[str, float]] = field(default_factory=dict)  # every detector, on or off
    timezone: str = "UTC"
    noise_profile: str = DEFAULT_NOISE_PROFILE
    persistence: tuple[int, int] = (3, 4)    # (N, M): N of M consecutive points past the line
    #: Detector parameters someone set (org, task or this series), by detector.
    explicit: dict[str, frozenset] = field(default_factory=dict)

    @property
    def primary(self) -> Optional[str]:
        return self.primaries[0] if self.primaries else None

    def on(self, name: str) -> bool:
        return name in self.detectors

    def p(self, name: str, param: str) -> float:
        """A detector parameter as configured for this kind (also when the detector is off,
        e.g. the baseline's windowing settings used by the latency detector)."""
        if name in self.params and param in self.params[name]:
            return self.params[name][param]
        return PARAMS[name][param].default


@dataclass
class VigilSettings:
    """Org-wide Vigil settings; tasks and series override parts of it."""
    detectors: dict[str, dict[str, DetectorConfig]] = field(default_factory=_default_detectors)
    sensitivity: float = DEFAULT_SENSITIVITY
    fdr_q: float = 0.02
    ensemble: str = "primary+1"
    hard_rules: bool = True
    # The task's timezone (IANA name): the default for regions that do not set their own.
    timezone: str = "UTC"
    tiers: dict[int, dict[str, float]] = field(default_factory=lambda: copy.deepcopy(DEFAULT_TIERS))
    health: HealthSettings = field(default_factory=HealthSettings)
    validator: ValidatorSettings = field(default_factory=ValidatorSettings)
    root_cause: RootCauseSettings = field(default_factory=RootCauseSettings)
    retention: RetentionSettings = field(default_factory=RetentionSettings)
    parallelism: ParallelismSettings = field(default_factory=ParallelismSettings)
    group: GroupSettings = field(default_factory=GroupSettings)
    noise: NoiseSettings = field(default_factory=NoiseSettings)
    sources: SourceSettings = field(default_factory=SourceSettings)
    impact: ImpactSettings = field(default_factory=ImpactSettings)
    annotations: AnnotationSettings = field(default_factory=AnnotationSettings)
    #: Public holidays as ISO dates (``2026-12-25``): the validator's known-changes check reads a
    #: traffic drop on one of these days as expected, not as an incident.
    holidays: list[str] = field(default_factory=list)
    # [{"match": {"signal":..,"region":..,"service":..,"labels":{..}},
    #   "detectors": {name: {"enabled": bool, "params": {..}}}, "sensitivity": float}]
    series_overrides: list[dict] = field(default_factory=list)

    # -- JSON -----------------------------------------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "detectors": {k: {d: c.to_dict() for d, c in sorted(v.items())}
                          for k, v in sorted(self.detectors.items())},
            "sensitivity": self.sensitivity, "fdr_q": self.fdr_q, "ensemble": self.ensemble,
            "hard_rules": self.hard_rules, "timezone": self.timezone,
            "tiers": {str(k): dict(v) for k, v in sorted(self.tiers.items())},
            "health": {"weights": dict(self.health.weights), "grades": dict(self.health.grades),
                       "availability_cap": self.health.availability_cap,
                       "availability_target": self.health.availability_target,
                       "error_slo": self.health.error_slo,
                       "latency_share_target": self.health.latency_share_target,
                       "min_coverage": self.health.min_coverage,
                       "gap_min_s": self.health.gap_min_s},
            "validator": vars(self.validator).copy(),
            "root_cause": vars(self.root_cause).copy(),
            "retention": vars(self.retention).copy(),
            "parallelism": vars(self.parallelism).copy(),
            "group": vars(self.group).copy(),
            "noise": {"profile": self.noise.profile},
            "sources": {"allowed_hosts": list(self.sources.allowed_hosts)},
            "impact": vars(self.impact).copy(),
            "annotations": {"enabled": self.annotations.enabled,
                            "maintenance_words": list(self.annotations.maintenance_words),
                            "deploy_words": list(self.annotations.deploy_words)},
            "holidays": list(self.holidays),
            "series_overrides": copy.deepcopy(self.series_overrides),
        }

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "VigilSettings":
        """Org defaults with ``data`` applied on top; validated."""
        return cls().merged(data or {})

    def merged(self, overrides: Optional[Mapping[str, Any]]) -> "VigilSettings":
        """A new settings object: this one with a partial dict (task overrides) applied.

        Any subset of :meth:`to_dict`'s shape is accepted. Unknown keys and out-of-range values
        raise :class:`SettingsError` listing every problem.
        """
        base = self.to_dict()
        problems: list[str] = []
        overrides = dict(overrides or {})
        _deep_merge(base, overrides, "", problems, _shape_template())
        # Every parameter a (partial) override names is explicitly set, whatever its value.
        # A stored settings dict carries its own "set" list; one stored before set-ness was
        # tracked names every parameter, so only the values that differ from the default count.
        for kind, dets in (overrides.get("detectors") or {}).items():
            for name, cfg in (dets or {}).items() if isinstance(dets, Mapping) else ():
                params = (cfg or {}).get("params") if isinstance(cfg, Mapping) else None
                slot = (base.get("detectors") or {}).get(kind, {}).get(name)
                if not isinstance(params, Mapping) or not isinstance(slot, dict) or \
                        "set" in cfg or name not in PARAMS:
                    continue
                if set(PARAMS[name]) <= set(params):          # a full, pre-tracking dict
                    named = {k for k, v in params.items()
                             if k in PARAMS[name] and v != PARAMS[name][k].default}
                else:
                    named = set(params)
                slot["set"] = sorted(set(slot.get("set") or []) | named)
        if problems:
            raise SettingsError(problems)
        out = _from_full_dict(base)
        out.validate()
        return out

    # -- validation -----------------------------------------------------------------------------
    def validate(self) -> "VigilSettings":
        p: list[str] = []
        if not SENSITIVITY_MIN <= self.sensitivity <= SENSITIVITY_MAX:
            p.append(f"sensitivity: must be between {SENSITIVITY_MIN} and {SENSITIVITY_MAX}, "
                     f"got {self.sensitivity}")
        if not 0 < self.fdr_q <= 0.5:
            p.append(f"fdr_q: must be in (0, 0.5], got {self.fdr_q}")
        from .tz import check_timezone
        tzp = check_timezone(self.timezone)
        if tzp:
            p.append(f"timezone: {tzp}")
        if not 0 < self.health.min_coverage <= 1:
            p.append("health.min_coverage: must be in (0, 1]")
        if not 300 <= self.health.gap_min_s <= 86400:
            p.append("health.gap_min_s: must be 300-86400 seconds")
        if self.ensemble not in ENSEMBLE_RULES:
            p.append(f"ensemble: must be one of {', '.join(ENSEMBLE_RULES)}, got {self.ensemble!r}")
        for kind, dets in self.detectors.items():
            if kind not in KINDS:
                p.append(f"detectors.{kind}: unknown signal kind (known: {', '.join(KINDS)})")
                continue
            for name, cfg in dets.items():
                _check_detector(f"detectors.{kind}.{name}", name, cfg.params, p)
            if not any(c.enabled for c in dets.values()):
                p.append(f"detectors.{kind}: at least one detector must be enabled")
        for tier, ov in self.tiers.items():
            if not isinstance(tier, int) or not 0 <= tier <= 9:
                p.append(f"tiers.{tier}: tier must be an integer 0-9")
            for k, v in ov.items():
                if k == "sensitivity" and not SENSITIVITY_MIN <= v <= SENSITIVITY_MAX:
                    p.append(f"tiers.{tier}.sensitivity: must be 0.1-10, got {v}")
                elif k == "min_dur_s" and not 0 <= v <= 86400:
                    p.append(f"tiers.{tier}.min_dur_s: must be 0-86400, got {v}")
                elif k not in ("sensitivity", "min_dur_s"):
                    p.append(f"tiers.{tier}.{k}: unknown field (sensitivity, min_dur_s)")
        h = self.health
        if set(h.weights) != {"availability", "latency", "errors", "saturation", "anomaly"}:
            p.append("health.weights: needs exactly availability, latency, errors, saturation, "
                     "anomaly")
        elif any(w < 0 for w in h.weights.values()) or sum(h.weights.values()) <= 0:
            p.append("health.weights: weights must be non-negative and not all zero")
        g = h.grades
        if set(g) != {"healthy", "watch", "at_risk"}:
            p.append("health.grades: needs healthy, watch and at_risk cutoffs")
        elif not 100 >= g["healthy"] > g["watch"] > g["at_risk"] > 0:
            p.append("health.grades: cutoffs must satisfy 100 >= healthy > watch > at_risk > 0")
        if not 0 <= h.availability_cap <= 100:
            p.append("health.availability_cap: must be 0-100")
        for f in ("availability_target", "error_slo", "latency_share_target"):
            if not 0.5 <= getattr(h, f) < 1:
                p.append(f"health.{f}: must be in [0.5, 1)")
        if not 0 <= self.root_cause.auto_severity <= 100:
            p.append("root_cause.auto_severity: must be 0-100")
        if not 0 <= float(self.validator.budget_usd) <= 1000:
            p.append("validator.budget_usd: must be 0-1000 (dollars)")
        if not 0 <= self.root_cause.max_per_run <= 50:
            p.append("root_cause.max_per_run: must be 0-50")
        if self.root_cause.budget_usd < 0:
            p.append("root_cause.budget_usd: must not be negative")
        if not 1 <= self.retention.default_days <= self.retention.ceiling_days:
            p.append("retention: need 1 <= default_days <= ceiling_days")
        if self.retention.ceiling_days > RETENTION_HARD_MAX_DAYS:
            p.append(f"retention.ceiling_days: at most {RETENTION_HARD_MAX_DAYS} days")
        if not 1 <= self.parallelism.cap <= PARALLELISM_HARD_MAX or self.parallelism.cpu_reserve < 0:
            p.append(f"parallelism: cap must be 1-{PARALLELISM_HARD_MAX} and cpu_reserve >= 0")
        slots = self.parallelism.agent_slots
        if not isinstance(slots, dict) or any(
                not isinstance(k, str) or isinstance(v, bool) or not isinstance(v, int)
                or not 1 <= v <= AGENT_SLOTS_MAX for k, v in (slots or {}).items()):
            p.append(f"parallelism.agent_slots: engine -> 1-{AGENT_SLOTS_MAX} runs at once")
        for role in ("validator", "root_cause"):
            _check_agent(role, getattr(self, role), p)
        _check_hosts(self.sources.allowed_hosts, p)
        if self.group.tau_s < 0 or not 0 < self.group.match_jaccard <= 1:
            p.append("group: tau_s must be >= 0 and match_jaccard in (0, 1]")
        if self.noise.profile not in NOISE_PROFILES:
            p.append(f"noise.profile: one of {', '.join(NOISE_PROFILES)}, got "
                     f"{self.noise.profile!r}")
        for i, ov in enumerate(self.series_overrides):
            _check_series_override(f"series_overrides[{i}]", ov, p)
        im = self.impact
        if not 0 <= im.follow_s <= 7 * 86400:
            p.append("impact.follow_s: must be 0-604800 seconds")
        if not 0 <= im.min_score <= 1:
            p.append("impact.min_score: must be in [0, 1]")
        if not 1 <= im.spike_factor <= 100:
            p.append("impact.spike_factor: must be 1-100")
        if not 1 <= im.max_tickets <= 5000:
            p.append("impact.max_tickets: must be 1-5000")
        for name in ("maintenance_words", "deploy_words"):
            words = getattr(self.annotations, name)
            if not isinstance(words, list) or len(words) > 50 or any(
                    not isinstance(w, str) or not 1 <= len(w.strip()) <= 60 for w in words):
                p.append(f"annotations.{name}: up to 50 words or phrases, 1-60 characters each")
        for i, d in enumerate(self.holidays):
            if not isinstance(d, str) or not _DATE_RE.fullmatch(d):
                p.append(f"holidays[{i}]: an ISO date (YYYY-MM-DD), got {d!r}")
        if p:
            raise SettingsError(p)
        return self

    # -- resolution -----------------------------------------------------------------------------
    def resolve(self, key: SeriesKey, kind: str, tier: Optional[int] = None) -> ResolvedSettings:
        """Settings for one series: kind defaults, then tier, then matching series overrides."""
        kind = kind if kind in self.detectors else "other"
        dets = {n: (c.enabled, dict(c.params)) for n, c in self.detectors[kind].items()}
        was_set = {n: set(c.set) for n, c in self.detectors[kind].items()}
        sens = self.sensitivity
        profile_name = self.noise.profile
        for ov in self.series_overrides:
            if _matches(ov.get("match") or {}, key) and (ov.get("noise") or {}).get("profile"):
                profile_name = ov["noise"]["profile"]
        prof = NOISE_PROFILES.get(profile_name, NOISE_PROFILES[DEFAULT_NOISE_PROFILE])
        default_dur = PARAMS["baseline_how"]["min_dur_s"].default
        min_dur = dets["baseline_how"][1].get("min_dur_s", default_dur)
        explicit = "min_dur_s" in was_set["baseline_how"]
        if not explicit:
            min_dur = prof.min_dur_s
        # the profile's opening z replaces the values it governs, unless someone set them
        for det, par in (("baseline_how", "z_open"), ("mstl", "z"), ("peers", "z")):
            if par not in was_set[det]:
                dets[det][1][par] = prof.z
        if tier is not None and tier in self.tiers:
            t = self.tiers[tier]
            if "sensitivity" in t:  # relative to the default, so the org knob still matters
                sens = sens * t["sensitivity"] / DEFAULT_SENSITIVITY
            if "min_dur_s" in t and not explicit:   # an explicit min_dur_s beats the tier's
                # tier durations are written for the balanced profile; scale for the others
                min_dur = int(round(t["min_dur_s"] * prof.min_dur_s / default_dur))
        for ov in self.series_overrides:
            if not _matches(ov.get("match") or {}, key):
                continue
            for name, d in (ov.get("detectors") or {}).items():
                en, params = dets[name]
                if "enabled" in d:
                    en = bool(d["enabled"])
                params.update(d.get("params") or {})
                dets[name] = (en, params)
                was_set[name] = set(was_set.get(name, set())) | set(d.get("params") or {})
                if name == "baseline_how" and "min_dur_s" in (d.get("params") or {}):
                    min_dur = d["params"]["min_dur_s"]
            if "sensitivity" in ov:
                sens = float(ov["sensitivity"])
        sens = min(max(sens, SENSITIVITY_MIN), SENSITIVITY_MAX)
        enabled = {n: p for n, (en, p) in dets.items() if en}
        primaries = tuple(d for d in KIND_PRIMARY.get(kind, ("baseline_how",)) if d in enabled)
        if not primaries:
            primaries = tuple(d for d in ("baseline_how", "latency", "errors", "counts", "mstl")
                              if d in enabled)[:1]
        return ResolvedSettings(kind=kind, detectors=enabled, primaries=primaries,
                                sensitivity=sens, z_scale=z_scale(sens), min_dur_s=int(min_dur),
                                fdr_q=self.fdr_q, ensemble=self.ensemble,
                                hard_rules=self.hard_rules,
                                params={n: p for n, (_, p) in dets.items()},
                                timezone=self.timezone, noise_profile=profile_name,
                                persistence=(prof.n, prof.m),
                                explicit={n: frozenset(v) for n, v in was_set.items()})

    def excluded(self, key: SeriesKey, start: int, end: int) -> Optional[dict]:
        """The exclusion window (S5 feedback: "not an anomaly") a finding on ``key`` over
        [start, end) falls inside, or None. A window may repeat every day or week (a nightly
        batch, a weekly maintenance slot): it is then matched on the same time of day/week."""
        for ov in self.series_overrides:
            if not _matches(ov.get("match") or {}, key):
                continue
            for w in ov.get("exclude") or ():
                ws, we = int(w["start"]), int(w["end"])
                period = {"day": 86400, "week": 7 * 86400}.get(str(w.get("every") or ""))
                if period:
                    span = we - ws
                    off = (int(start) - ws) % period
                    if off + (int(end) - int(start)) <= span + 300:
                        return dict(w)
                elif ws - 300 <= int(start) and int(end) <= we + 300:
                    return dict(w)
        return None


# ---------------------------------------------------------------------------------------------

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ENGINE_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,63}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,119}$")
_HOST_RE = re.compile(r"^(\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")


def _check_agent(role: str, cfg: Any, p: list[str]) -> None:
    """The shape of an engine and model name. Whether the engine exists and lists the model is
    checked against the install (``vigil.engines``) when the settings are saved."""
    engine, model = getattr(cfg, "engine", ""), getattr(cfg, "model", "")
    if not isinstance(engine, str) or not _ENGINE_RE.fullmatch(engine):
        p.append(f"{role}.engine: name a registered engine (e.g. claude_code, codex), got "
                 f"{engine!r}")
    if not isinstance(model, str) or (model and not _MODEL_RE.fullmatch(model)):
        p.append(f"{role}.model: a model name (letters, digits, . _ : / @ + -), or empty for the "
                 "engine's default")


_INTERNAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".svc",
                      ".cluster.local")


def _non_public() -> list:
    import ipaddress

    return [ipaddress.ip_network(n) for n in (
        "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
        "172.16.0.0/12", "192.0.0.0/24", "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/4",
        "240.0.0.0/4", "::/128", "::1/128", "::ffff:0:0/96", "64:ff9b::/96", "fc00::/7",
        "fe80::/10", "ff00::/8")]


_NON_PUBLIC = _non_public()


def _check_hosts(hosts: Any, p: list[str]) -> None:
    import ipaddress

    if not isinstance(hosts, list) or len(hosts) > 200:
        p.append("sources.allowed_hosts: a list of at most 200 hosts or networks")
        return
    for h in hosts:
        text = str(h).strip().lower() if isinstance(h, str) else ""
        try:
            net = ipaddress.ip_network(text, strict=False)
        except ValueError:
            net = None
        if net is not None:
            # An org may allow PUBLIC networks only. Loopback, private (RFC 1918), ULA, CGNAT,
            # link-local and the like are the operator's to allow (BOSS_VIGIL_PRIVATE_SOURCES).
            if not net.is_global or any(net.overlaps(x) for x in _NON_PUBLIC
                                        if x.version == net.version):
                p.append(f"sources.allowed_hosts: {text} includes private, loopback or internal "
                         "addresses; only the operator can allow those "
                         "(BOSS_VIGIL_PRIVATE_SOURCES)")
            continue
        if not text or len(text) > 253 or not _HOST_RE.fullmatch(text):
            p.append(f"sources.allowed_hosts: {str(h)[:60]!r} is not a host name, *.domain or "
                     "IP network")
        elif "." not in text.lstrip("*.") or text.endswith(_INTERNAL_SUFFIXES) or \
                text.lstrip("*.") in ("localhost",):
            p.append(f"sources.allowed_hosts: {text} is an internal name; only the operator can "
                     "allow internal sources (BOSS_VIGIL_PRIVATE_SOURCES)")


def _check_detector(path: str, name: str, params: Mapping[str, Any], p: list[str]) -> None:
    if name not in PARAMS:
        p.append(f"{path}: unknown detector (known: {', '.join(DETECTORS)})")
        return
    for k, v in params.items():
        spec = PARAMS[name].get(k)
        if spec is None:
            p.append(f"{path}.params.{k}: unknown parameter (known: {', '.join(PARAMS[name])})")
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
            p.append(f"{path}.params.{k}: must be a number, got {v!r}")
        elif not spec.lo <= v <= spec.hi:
            p.append(f"{path}.params.{k}: must be between {spec.lo} and {spec.hi} {spec.unit}, "
                     f"got {v}")
        elif spec.integer and int(v) != v:
            p.append(f"{path}.params.{k}: must be a whole number, got {v}")
    if name == "baseline_how" and params.get("z_hold", 2) > params.get("z_open", 4):
        p.append(f"{path}.params: z_hold must not exceed z_open")


def _check_series_override(path: str, ov: Any, p: list[str]) -> None:
    if not isinstance(ov, Mapping):
        p.append(f"{path}: must be an object")
        return
    extra = set(ov) - {"match", "detectors", "sensitivity", "exclude", "note", "noise"}
    if extra:
        p.append(f"{path}: unknown fields {sorted(extra)} (a series may override match, "
                 "detectors, sensitivity, exclude, note, noise)")
    if "noise" in ov:
        nz = ov["noise"]
        if not isinstance(nz, Mapping) or set(nz) - {"profile"} or \
                nz.get("profile") not in NOISE_PROFILES:
            p.append(f"{path}.noise: {{profile: {' | '.join(NOISE_PROFILES)}}}")
    for j, w in enumerate(ov.get("exclude") or []):
        ok = isinstance(w, Mapping) and set(w) <= {"start", "end", "reason", "every"} and all(
            isinstance(w.get(k), int) and not isinstance(w.get(k), bool) for k in ("start", "end"))
        if not ok or w["end"] <= w["start"] or w.get("every") not in (None, "day", "week") \
                or (w.get("reason") is not None and not isinstance(w.get("reason"), str)):
            p.append(f"{path}.exclude[{j}]: {{start, end}} epoch seconds (end after start), "
                     "optional reason and every (day | week)")
    if "note" in ov and not isinstance(ov["note"], str):
        p.append(f"{path}.note: text")
    m = ov.get("match")
    if not isinstance(m, Mapping) or not m.get("signal"):
        p.append(f"{path}.match: needs at least a signal")
    elif set(m) - {"signal", "region", "service", "labels"}:
        p.append(f"{path}.match: only signal, region, service, labels")
    if "sensitivity" in ov and not SENSITIVITY_MIN <= ov["sensitivity"] <= SENSITIVITY_MAX:
        p.append(f"{path}.sensitivity: must be 0.1-10")
    for name, d in (ov.get("detectors") or {}).items():
        if name not in PARAMS:
            p.append(f"{path}.detectors.{name}: unknown detector")
            continue
        if not isinstance(d, Mapping) or set(d) - {"enabled", "params"}:
            p.append(f"{path}.detectors.{name}: only enabled and params")
            continue
        _check_detector(f"{path}.detectors.{name}", name, d.get("params") or {}, p)


def _matches(m: Mapping[str, Any], key: SeriesKey) -> bool:
    from .series import canonical_signal_id

    # Overrides and exclusions stored before duplicate ids became label-safe name "x~2".
    if canonical_signal_id(m.get("signal")) != canonical_signal_id(key.signal):
        return False
    if m.get("region") is not None and m["region"] != key.region:
        return False
    if m.get("service") is not None and m["service"] != key.service:
        return False
    for lk, lv in (m.get("labels") or {}).items():
        if key.label(lk) != lv:
            return False
    return True


def _annotation_settings(a: Mapping[str, Any]) -> AnnotationSettings:
    out = AnnotationSettings()
    if "enabled" in a:
        out.enabled = bool(a["enabled"])
    for name in ("maintenance_words", "deploy_words"):
        if name in a:
            v = a[name]
            setattr(out, name, [str(w).strip() for w in v] if isinstance(v, (list, tuple))
                    else v)
    return out


def _shape_template() -> dict:
    return VigilSettings().to_dict()


_FREE_FORM = {"series_overrides", "tiers"}


def _deep_merge(base: dict, over: Mapping, path: str, problems: list[str], tmpl: Any) -> None:
    for k, v in over.items():
        here = f"{path}.{k}" if path else str(k)
        if isinstance(tmpl, dict) and k not in tmpl and path.split(".")[0] not in _FREE_FORM \
                and here != "tiers":
            problems.append(f"{here}: unknown setting")
            continue
        if here == "parallelism.agent_slots":
            # engine -> slots: any engine name (validate() checks the values).
            if not isinstance(v, Mapping):
                problems.append(f"{here}: must be an object of engine -> runs at once")
                continue
            base[k] = {**(base.get(k) or {}), **{str(e).strip().lower(): n
                                                for e, n in v.items()}}
            continue
        if here in _FREE_FORM:
            if here == "tiers":
                if not isinstance(v, Mapping):
                    problems.append("tiers: must be an object of tier -> overrides")
                    continue
                for tk, tv in v.items():
                    base["tiers"][str(tk)] = {**base["tiers"].get(str(tk), {}), **dict(tv or {})}
            else:
                base[k] = copy.deepcopy(v)
            continue
        if isinstance(v, Mapping) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v, here, problems, tmpl.get(k) if isinstance(tmpl, dict) else None)
        else:
            base[k] = copy.deepcopy(v)


def _from_full_dict(d: dict) -> VigilSettings:
    problems: list[str] = []
    dets = _default_detectors()
    for kind, m in d.get("detectors", {}).items():
        if kind not in dets:
            problems.append(f"detectors.{kind}: unknown signal kind")
            continue
        for name, c in m.items():
            if name not in PARAMS:
                problems.append(f"detectors.{kind}.{name}: unknown detector")
                continue
            en = c.get("enabled", True)
            if not isinstance(en, bool):
                problems.append(f"detectors.{kind}.{name}.enabled: must be true or false, "
                                f"got {en!r}")
                continue
            given = dict(c.get("params") or {})
            if "set" in c:
                was_set = frozenset(str(k) for k in c.get("set") or [] if k in PARAMS[name])
            else:   # stored before set-ness was tracked: what differs from the default
                was_set = frozenset(k for k, v in given.items()
                                    if k in PARAMS[name] and v != PARAMS[name][k].default)
            dets[kind][name] = DetectorConfig(enabled=en,
                                              params={**default_params(name), **given},
                                              set=was_set)
    for path, v in (("hard_rules", d.get("hard_rules")),
                    ("validator.adjudicate", (d.get("validator") or {}).get("adjudicate"))):
        if not isinstance(v, bool):
            problems.append(f"{path}: must be true or false, got {v!r}")
    for i, ov in enumerate(d.get("series_overrides") or []):
        for name, dd in ((ov or {}).get("detectors") or {}).items() if isinstance(ov, Mapping) \
                else ():
            if isinstance(dd, Mapping) and "enabled" in dd and not isinstance(dd["enabled"], bool):
                problems.append(f"series_overrides[{i}].detectors.{name}.enabled: must be true "
                                f"or false, got {dd['enabled']!r}")
    if problems:
        raise SettingsError(problems)
    try:
        tiers = {int(k): dict(v) for k, v in d.get("tiers", {}).items()}
    except (TypeError, ValueError):
        raise SettingsError(["tiers: keys must be tier numbers"]) from None
    h = d["health"]
    try:
        return VigilSettings(
            detectors=dets, sensitivity=float(d["sensitivity"]), fdr_q=float(d["fdr_q"]),
            ensemble=str(d["ensemble"]), hard_rules=d["hard_rules"], tiers=tiers,
            timezone=str(d.get("timezone") or "UTC"),
            health=HealthSettings(weights=dict(h["weights"]), grades=dict(h["grades"]),
                                  availability_cap=float(h["availability_cap"]),
                                  availability_target=float(h["availability_target"]),
                                  error_slo=float(h["error_slo"]),
                                  latency_share_target=float(h["latency_share_target"]),
                                  min_coverage=float(h.get("min_coverage", 0.8)),
                                  gap_min_s=int(h.get("gap_min_s", 3600))),
            validator=ValidatorSettings(**d["validator"]),
            root_cause=RootCauseSettings(**d["root_cause"]),
            retention=RetentionSettings(**d["retention"]),
            parallelism=ParallelismSettings(**d["parallelism"]),
            group=GroupSettings(**d["group"]),
            noise=NoiseSettings(profile=str((d.get("noise") or {}).get("profile")
                                            or DEFAULT_NOISE_PROFILE)),
            impact=ImpactSettings(**(d.get("impact") or {})),
            annotations=_annotation_settings(d.get("annotations") or {}),
            holidays=[str(x) for x in d.get("holidays") or []],
            sources=SourceSettings(allowed_hosts=[str(h).strip().lower() for h in
                                                  (d.get("sources") or {}).get("allowed_hosts")
                                                  or []]),
            series_overrides=list(d.get("series_overrides") or []),
        )
    except (TypeError, ValueError) as e:
        raise SettingsError([f"settings: {e}"]) from None
