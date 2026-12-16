"""What every Vigil setting means, in plain words: the registry the console's Settings screen
renders beside each knob (BOSSAPP-1678, S6; BUILD.md "Settings").

ONE SOURCE. The store holds exactly ``vigil.settings.VigilSettings.to_dict()``; its detector
parameters and detectors are documented once, in that module (``PARAMS``, ``DETECTOR_DOCS``,
``KIND_DETECTORS``), and served from here as JSON. The org-level knobs, which S2 does not
document, are documented in ``KNOBS`` below, keyed by their path in the stored JSON. The console
carries no copy of any of this text.
"""
from __future__ import annotations

from typing import Any

from . import settings as vs
from . import settings_store

#: Kept for older consoles: the store and S2 name every parameter the same now.
PARAM_ALIASES: dict[str, dict[str, str]] = {}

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
    "fdr_q": {
        "label": "False-discovery rate (q)", "unit": "share", "lo": 0.0001, "hi": 0.5,
        "step": 0.005,
        "doc": "Of everything a run reports, at most this share is expected to be chance. "
               "Applied across every window of every series at once (Benjamini-Hochberg). "
               "0.02 means about 1 in 50."},
    "ensemble": {
        "label": "Detectors that must agree", "options": {
            "primary+1": "The signal kind's main detector and at least one other.",
            "any": "Any one detector is enough (most findings, most noise).",
            "majority": "More than half of the detectors that ran (fewest findings)."},
        "doc": "How many detectors must vote for a window before it becomes a finding."},
    "hard_rules": {
        "label": "Hard rules",
        "doc": "Always report the clear-cut cases, even when the statistics alone would not: "
               "traffic at zero where there was traffic last week, utilisation over its limit, "
               "heavy throttling."},
    "tiers": {
        "label": "Priority overrides",
        "doc": "Watch important regions more closely. Each fleet priority gets its own "
               "sensitivity and minimum duration: priority 0 (critical) reacts sooner and to "
               "smaller changes than priority 3 (low or build-out)."},
    "tiers.sensitivity": {
        "label": "Sensitivity", "lo": 0.1, "hi": 10, "step": 0.1,
        "doc": "Replaces the org sensitivity for regions of this priority."},
    "tiers.min_dur_s": {
        "label": "Minimum duration",
        "unit": "seconds", "lo": 0, "hi": 86400, "step": 60,
        "doc": "A window shorter than this is dropped as a blip, for regions of this priority."},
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
    "health.weights.anomaly": {"label": "Anomalies", "lo": 0, "hi": 1, "step": 0.05,
                                    "doc": "Confirmed problems, weighted by severity."},
    "health.grades": {
        "label": "Grade cutoffs",
        "doc": "The score each grade starts at. Below At risk is Unhealthy. Missing data is "
               "Unknown, never good."},
    "health.grades.healthy": {"label": "Healthy from", "lo": 0, "hi": 100, "step": 1,
                                     "doc": "Scores at or above this are Healthy."},
    "health.grades.watch": {"label": "Watch from", "lo": 0, "hi": 100, "step": 1,
                                   "doc": "Scores at or above this, below Healthy, are Watch."},
    "health.grades.at_risk": {"label": "At risk from", "lo": 0, "hi": 100, "step": 1,
                                     "doc": "Scores at or above this, below Watch, are At risk."},
    "health.availability_cap": {
        "label": "Missed availability caps at", "lo": 0, "hi": 100, "step": 1,
        "doc": "A service that missed its availability objective scores at most this, however "
               "good everything else was."},
    "timezone": {
        "label": "Default timezone",
        "doc": "The local time used for hour-of-week baselines and daily cycles when a region "
               "or task names none (an IANA name such as Europe/Dublin). A region's own timezone "
               "wins; Vigil flags a region whose busy hours fit another zone much better."},
    "health.min_coverage": {
        "label": "Least data to grade", "unit": "share", "lo": 0.01, "hi": 1, "step": 0.05,
        "doc": "Below this share of the period present, an availability signal (or data-plane "
               "traffic) is not trusted: availability, and so the grade, is Unknown."},
    "health.gap_min_s": {
        "label": "A data gap counts from", "unit": "seconds", "lo": 300, "hi": 86400, "step": 300,
        "doc": "A stretch at least this long with no data in an availability or data-plane "
               "signal is unknown time: it is not counted as available, and it caps the grade "
               "at Watch rather than reading as an outage."},
    "health.availability_target": {
        "label": "Availability objective", "unit": "share", "lo": 0.5, "hi": 0.99999, "step": 0.0001,
        "doc": "The availability a service must reach in the period (0.999 = 99.9%). Missing it "
               "caps the score. A health skill can set its own per service."},
    "health.error_slo": {
        "label": "Error objective", "unit": "share", "lo": 0.5, "hi": 0.99999, "step": 0.0001,
        "doc": "The success objective error-budget burn is measured against (0.999 = 99.9%)."},
    "health.latency_share_target": {
        "label": "Latency objective", "unit": "share", "lo": 0.5, "hi": 0.99999, "step": 0.001,
        "doc": "The share of time latency must meet its target to score full marks."},
    "group.tau_s": {
        "label": "Findings join a problem within", "unit": "seconds", "lo": 0, "hi": 86400,
        "step": 60,
        "doc": "Findings that start this close together (and touch related services or "
               "regions) are one problem. One cause seen in 5 regions is one problem."},
    "group.ongoing_gap_s": {
        "label": "Still the same problem after a gap of", "unit": "seconds", "lo": 0,
        "hi": 7 * 86400, "step": 300,
        "doc": "A problem that stops and comes back within this gap stays one problem."},
    "group.match_jaccard": {
        "label": "Same problem as last report when overlap is", "unit": "share", "lo": 0,
        "hi": 1, "step": 0.05,
        "doc": "How much a problem must overlap one in the previous report (signals, services, "
               "regions) to count as ongoing rather than new."},
    "sources.allowed_hosts": {
        "label": "Metric hosts Vigil may call",
        "doc": "Host names (or *.domain) a metric source may point at. Empty: any host the "
               "network allows, except internal addresses."},
    "impact.follow_s": {
        "label": "Tickets count for a problem until", "unit": "seconds after it ends", "lo": 0,
        "hi": 604800, "step": 3600,
        "doc": "A ticket opened during a problem, or this long after it ended, can be its "
               "customer impact. It also has to share a service, region or error signature."},
    "impact.min_score": {
        "label": "Ticket match needed", "lo": 0, "hi": 1, "step": 0.05,
        "doc": "How sure the match between a ticket and a problem must be before the ticket "
               "is shown as the problem's customer impact. Higher shows fewer, surer tickets."},
    "impact.embedding_similarity": {
        "label": "Also match ticket wording",
        "doc": "Also compare a ticket's title with the problem's log messages, with a small "
               "local model (no cost, nothing leaves BOSS). Off: match on service, region and "
               "error signature only."},
    "impact.spike_factor": {
        "label": "A ticket burst is", "unit": "× the usual hourly rate", "lo": 1, "hi": 100,
        "step": 0.5,
        "doc": "An hour with this many times its usual number of tickets, which no problem "
               "explains, is reported on its own: customers felt something the metrics missed."},
    "impact.max_tickets": {
        "label": "Tickets read per run", "lo": 1, "hi": 5000, "step": 50,
        "doc": "The report caps its ticket inventory here and prioritizes known high-severity tickets when merging sources."},
    "annotations.enabled": {
        "label": "Read Grafana annotations",
        "doc": "On: each run reads the annotations the dashboards show (through the Grafana "
               "source or its MCP server, read-only) for planned maintenance and deploys. Off: "
               "annotations are not read."},
    "annotations.maintenance_words": {
        "label": "Maintenance words",
        "doc": "An annotation whose tags or text contain one of these words or phrases is a "
               "planned-maintenance window. Anything found inside it, on the region, host or "
               "service it names (or everywhere the dashboard covers when it names none), is "
               "shown as context under the window and never opened as a problem."},
    "annotations.deploy_words": {
        "label": "Deploy words",
        "doc": "An annotation whose tags or text contain one of these words is a deploy or a "
               "release. Root cause sees it as a change that could explain a problem. It never "
               "hides anything."},
    "holidays": {
        "label": "Public holidays",
        "doc": "Dates (YYYY-MM-DD) when lower traffic is expected. A drop on one of these days "
               "is read as the holiday, not an incident."},
    "series_overrides": {
        "label": "Per-series tuning",
        "doc": "Detector settings for single series (a signal in a region or service), "
               "written when someone tunes a finding from a report. Kept as configuration."},
    "validator.engine": {
        "label": "Validator engine",
        "doc": "The coding agent or model provider that settles a disagreement between the "
               "deterministic checks, set apart from BOSS's global routing."},
    "validator.model": {
        "label": "Validator model",
        "doc": "The model that engine uses for validation. Empty uses the engine's default. An explicit Codex report model uses high reasoning."},
    "validator.adjudicate": {
        "label": "Agent settles disagreements",
        "doc": "On: when the checks disagree, the validator agent decides. Off: the finding is "
               "marked inconclusive and no model is called. Spends tokens on every run that has "
               "disagreements: one agent call per undecided finding (agreed findings and "
               "previews cost nothing)."},
    "validator.budget_usd": {
        "label": "Validation budget per run", "unit": "USD", "lo": 0, "hi": 1000, "step": 0.5,
        "doc": "The most one run spends on the validator agent. It checks the findings that "
               "matter most first: those on a Sev2 line or a dashboard threshold, then the most "
               "severe. When the budget is used, the findings left are marked \"not "
               "agent-checked\" in the report. Findings the checks settle by themselves (a "
               "chronic burn, a breach a threshold already confirms, an artefact on a sparse "
               "rate) never use it. 0 means the agent checks nothing."},
    "root_cause.engine": {
        "label": "Root-cause engine",
        "doc": "The coding agent that investigates problems, with the repos, logs and hosts the "
               "health skill names. Set it apart from validation and from BOSS's routing, for "
               "example Codex."},
    "root_cause.model": {
        "label": "Root-cause model",
        "doc": "The model that engine uses for root cause. Empty uses the engine's default. An explicit Codex report model uses high reasoning."},
    "root_cause.weekly_analysis": {"label": "Model-written weekly evidence review",
        "doc": "The root-cause model reads the week's metrics and incident evidence (ticket "
               "reported impact, cause and mitigation, redacted) and writes the review before "
               "publication. Spends tokens on every weekly run: one agent run, typically "
               "$0.10-0.50, within the root-cause budget. Off: metrics-only report, $0."},
    "root_cause.analyze_previews": {"label": "Include model analysis in weekly previews",
        "doc": "Run the same weekly review in a preview (dry run) too. Off by default, so a "
               "preview costs $0; on, every preview spends tokens like a weekly run, within "
               "the root-cause budget."},
    "root_cause.auto_severity": {
        "label": "Investigate on its own from severity", "lo": 0, "hi": 100, "step": 1,
        "doc": "Confirmed problems at or above this severity get a root cause without anyone "
               "asking. The rest wait for a click. Spends tokens on every run with such a "
               "problem: one agent run each, up to the per-run cap and budget."},
    "root_cause.max_per_run": {
        "label": "Automatic root causes per run", "lo": 0, "hi": 50, "step": 1,
        "doc": "At most this many root causes start on their own in one run (each spends "
               "tokens; 0 means none start on their own)."},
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
    "parallelism.agent_slots": {
        "label": "Agent runs at once, per engine", "lo": 1, "hi": 16, "step": 1, "unit": "runs",
        "doc": "How many Vigil agent runs (validator, root cause, skill author) each engine runs "
               "at the same time, across the install. A CLI engine signed in as one account "
               "(Codex, Claude Code) defaults to 1: parallel sessions hit its rate limit. An API "
               "engine defaults to 4. A run past the limit waits its turn, and Investigate says "
               "so instead of starting."},
}


KNOBS["noise.profile"] = {
    "label": "Noise profile",
    "options": {name: prof.doc for name, prof in vs.NOISE_PROFILES.items()},
    "doc": "How sustained a deviation must be before it is reported, for every detector and "
           "for Grafana thresholds: N of M consecutive points past the line (gaps never count "
           "as passes), a minimum duration and the opening z. Balanced is the default; a "
           "single signal can use another profile (per-signal overrides)."}


def _detectors() -> dict[str, Any]:
    detectors = {}
    for name, params in vs.PARAMS.items():
        detectors[name] = {
            "doc": vs.DETECTOR_DOCS.get(name, ""),
            "params": {p: {"default": spec.default, "lo": spec.lo, "hi": spec.hi,
                           "unit": spec.unit, "doc": spec.doc, "integer": spec.integer}
                       for p, spec in params.items()},
        }
    return {"detectors": detectors,
            "kind_detectors": {k: list(v) for k, v in vs.KIND_DETECTORS.items()},
            "kind_primary": dict(vs.KIND_PRIMARY)}


def registry() -> dict[str, Any]:
    """Everything the Settings screen explains: knobs, kinds, detectors and their parameters."""
    return {"knobs": KNOBS, "kinds": KIND_DOCS, "aliases": PARAM_ALIASES,
            "ensembles": list(vs.ENSEMBLE_RULES),
            "noise_profiles": {name: {"n": p.n, "m": p.m, "min_dur_s": p.min_dur_s, "z": p.z,
                                      "doc": p.doc} for name, p in vs.NOISE_PROFILES.items()},
            "retention_hard_max_days": settings_store.RETENTION_HARD_MAX_DAYS,
            **_detectors()}
