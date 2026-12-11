"""What every Vigil setting means, in plain words: the registry the console's Settings screen
renders beside each knob (BOSSAPP-1678, S6; BUILD.md "Settings").

ONE SOURCE. Detector parameters and detectors are documented once, in S2's `vigil.settings`
(`PARAMS`, `DETECTOR_DOCS`, `KIND_DETECTORS`); this module serves them as JSON and adds the
org-level knobs that the settings store (`settings_store`, S1) holds and S2 does not document.
The console never carries a copy of any of this text.

The store and S2 name a few detector parameters differently (the store keeps `"15m"`-style
durations, S2 counts seconds). `PARAM_ALIASES` maps the store's names onto S2's, so the screen
finds the explanation whichever name the saved settings use, until S2's dataclasses take over
the store's validation (settings_store.validate is the seam).
"""
from __future__ import annotations

from typing import Any

from . import settings_store

#: The store's detector parameter name -> S2's PARAMS name, per detector.
PARAM_ALIASES: dict[str, dict[str, str]] = {
    "baseline_how": {"smooth": "smooth_s", "min_dur": "min_dur_s", "merge_gap": "merge_gap_s"},
    "mstl": {"min_history": "min_history_days"},
    "pelt": {"penalty": "penalty_mult"},
    "latency": {"abs_floor": "abs_floor_ms"},
}

#: Signal kinds, in words.
KIND_DOCS: dict[str, str] = {
    "availability": "Is it up and answering: success rate, probes, or time up.",
    "latency": "How long requests take (p95, p99).",
    "errors": "Failed requests: 5xx, exceptions, error ratio.",
    "traffic": "How much is served: requests, connections, bytes.",
    "saturation": "How full it is: CPU, memory, connections, throttling.",
    "queue": "Backlog: queue depth, lag, waiting work.",
    "business": "Business numbers: orders, sign-ups, payments.",
    "other": "Anything else. Gets the safe default set.",
}

#: Org-level knobs, keyed by their path in the settings store's JSON.
KNOBS: dict[str, dict[str, Any]] = {
    "sensitivity": {
        "label": "Sensitivity", "unit": "", "lo": 0.1, "hi": 10, "step": 0.1,
        "doc": "One knob for how readily Vigil calls something an anomaly. 4 is the default. "
               "Higher finds more (every z threshold drops), lower finds fewer. Thresholds "
               "scale by the square root of 4 / sensitivity, so 8 lowers them about 30% and 2 "
               "raises them about 40%."},
    "false_positives.fdr_q": {
        "label": "False-discovery rate (q)", "unit": "share", "lo": 0.0001, "hi": 0.5,
        "step": 0.005,
        "doc": "Of everything a run reports, at most this share is expected to be chance. "
               "Applied across every window of every series at once (Benjamini-Hochberg). "
               "0.02 means about 1 in 50."},
    "false_positives.ensemble": {
        "label": "Detectors that must agree", "options": {
            "primary+1": "The signal kind's main detector and at least one other.",
            "any": "Any one detector is enough (most findings, most noise).",
            "majority": "More than half of the detectors that ran (fewest findings)."},
        "doc": "How many detectors must vote for a window before it becomes a finding."},
    "false_positives.hard_rules": {
        "label": "Hard rules",
        "doc": "Always report the clear-cut cases, even when the statistics alone would not: "
               "traffic at zero where there was traffic last week, utilisation over its limit, "
               "heavy throttling."},
    "tier_overrides": {
        "label": "Tier overrides",
        "doc": "Watch important regions more closely. Each tier gets its own sensitivity and "
               "minimum duration: tier 0 (critical) reacts sooner and to smaller changes than "
               "tier 3 (low or build-out)."},
    "tier_overrides.sensitivity": {
        "label": "Sensitivity", "lo": 0.1, "hi": 10, "step": 0.1,
        "doc": "Replaces the org sensitivity for regions of this tier."},
    "tier_overrides.min_dur": {
        "label": "Minimum duration",
        "doc": "A window shorter than this is dropped as a blip, for regions of this tier. "
               "Written like 10m, 1h."},
    "baseline_weeks": {
        "label": "Baseline weeks", "lo": 1, "hi": 8, "step": 1, "unit": "weeks",
        "doc": "How many previous weeks form the normal range. Each run re-pulls them from the "
               "metrics source, so nothing is kept past retention."},
    "peers": {
        "label": "Peer comparison",
        "doc": "Compare each region with the other regions in its group at the same moment. "
               "Catches one region that is worse than its peers even when its own history "
               "looks normal, such as after a bad regional deploy."},
    "health.weights": {
        "label": "Health weights",
        "doc": "How much each part counts toward a service's 0-100 health score. Availability "
               "counts most. Weights of a missing part are shared out among the rest."},
    "health.weights.availability": {"label": "Availability", "lo": 0, "hi": 1, "step": 0.05,
                                    "doc": "Share of requests served well, or of time up."},
    "health.weights.latency": {"label": "Latency", "lo": 0, "hi": 1, "step": 0.05,
                               "doc": "Share of time latency met its target."},
    "health.weights.errors": {"label": "Errors", "lo": 0, "hi": 1, "step": 0.05,
                              "doc": "How much of the error budget the period burned."},
    "health.weights.saturation": {"label": "Saturation", "lo": 0, "hi": 1, "step": 0.05,
                                  "doc": "Headroom left on CPU, memory, connections and queues."},
    "health.weights.anomaly_load": {"label": "Anomalies", "lo": 0, "hi": 1, "step": 0.05,
                                    "doc": "Confirmed problems, weighted by severity."},
    "health.grade_cutoffs": {
        "label": "Grade cutoffs",
        "doc": "The score each grade starts at. Below At risk is Unhealthy. Missing data is "
               "Unknown, never good."},
    "health.grade_cutoffs.healthy": {"label": "Healthy from", "lo": 0, "hi": 100, "step": 1,
                                     "doc": "Scores at or above this are Healthy."},
    "health.grade_cutoffs.watch": {"label": "Watch from", "lo": 0, "hi": 100, "step": 1,
                                   "doc": "Scores at or above this, below Healthy, are Watch."},
    "health.grade_cutoffs.at_risk": {"label": "At risk from", "lo": 0, "hi": 100, "step": 1,
                                     "doc": "Scores at or above this, below Watch, are At risk."},
    "health.availability_cap": {
        "label": "Missed availability caps at", "lo": 0, "hi": 100, "step": 1,
        "doc": "A service that missed its availability objective scores at most this, however "
               "good everything else was."},
    "validator.engine": {
        "label": "Validator engine",
        "doc": "The coding agent or model provider that settles a disagreement between the "
               "deterministic checks. Empty: BOSS's model routing decides."},
    "validator.model": {
        "label": "Validator model",
        "doc": "The model that engine uses for validation. Empty: the engine's default."},
    "validator.adjudicate": {
        "label": "Agent settles disagreements",
        "doc": "On: when the checks disagree, the validator agent decides. Off: the finding is "
               "marked inconclusive and no model is called."},
    "root_cause.engine": {
        "label": "Root-cause engine",
        "doc": "The coding agent that investigates problems, with the repos, logs and hosts the "
               "health skill names. Set it apart from validation and from BOSS's routing, for "
               "example Codex. Empty: BOSS's model routing decides."},
    "root_cause.model": {
        "label": "Root-cause model",
        "doc": "The model that engine uses for root cause. Empty: the engine's default."},
    "root_cause.auto_severity": {
        "label": "Investigate on its own from severity", "lo": 0, "hi": 100, "step": 1,
        "doc": "Confirmed problems at or above this severity get a root cause without anyone "
               "asking. The rest wait for a click."},
    "root_cause.max_per_run": {
        "label": "Automatic root causes per run", "lo": 0, "hi": 50, "step": 1,
        "doc": "At most this many root causes start on their own in one run."},
    "root_cause.budget_usd": {
        "label": "Root-cause budget per run", "unit": "USD", "lo": 0, "hi": 100000, "step": 1,
        "doc": "Root-cause spend in one run stops at this amount. Empty: the task's budget."},
    "retention.default_days": {
        "label": "Keep run data for", "unit": "days", "lo": 1,
        "hi": settings_store.RETENTION_HARD_MAX_DAYS, "step": 1,
        "doc": "After this many days a run's folder (aggregates, findings, reports, root-cause "
               "notes) is deleted. A task may ask for less, never more than the ceiling."},
    "retention.ceiling_days": {
        "label": "Longest any task may keep it", "unit": "days", "lo": 1,
        "hi": settings_store.RETENTION_HARD_MAX_DAYS, "step": 1,
        "doc": "The org's ceiling on retention. Legal hold is the only way past it."},
    "parallelism.cap": {
        "label": "Regions at once, at most", "lo": 1, "hi": 20, "step": 1,
        "doc": "A run collects and checks at most this many regions at the same time. It "
               "also stays under the host's free CPU and the metrics source's rate limit."},
    "parallelism.cpu_reserve": {
        "label": "CPU cores kept free", "lo": 0, "hi": 64, "step": 1,
        "doc": "Cores a run leaves for everything else on the host."},
}


def _detectors() -> dict[str, Any]:
    """S2's detector registry as JSON, or an empty one while S2 is not installed."""
    try:
        from . import settings as s2
    except Exception:  # noqa: BLE001 — S2 not merged yet: the screen shows the names only
        return {"detectors": {}, "kind_detectors": {}, "kind_primary": {}}
    detectors = {}
    for name, params in s2.PARAMS.items():
        detectors[name] = {
            "doc": s2.DETECTOR_DOCS.get(name, ""),
            "params": {p: {"default": spec.default, "lo": spec.lo, "hi": spec.hi,
                           "unit": spec.unit, "doc": spec.doc, "integer": spec.integer}
                       for p, spec in params.items()},
        }
    return {"detectors": detectors,
            "kind_detectors": {k: list(v) for k, v in s2.KIND_DETECTORS.items()},
            "kind_primary": dict(s2.KIND_PRIMARY)}


def registry() -> dict[str, Any]:
    """Everything the Settings screen explains: knobs, kinds, detectors and their parameters."""
    return {"knobs": KNOBS, "kinds": KIND_DOCS, "aliases": PARAM_ALIASES,
            "ensembles": list(settings_store.ENSEMBLES),
            "retention_hard_max_days": settings_store.RETENTION_HARD_MAX_DAYS,
            **_detectors()}
