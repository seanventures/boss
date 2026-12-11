"""Vigil settings: org defaults in Postgres (configuration), validated JSON, with history
(BOSSAPP-1675; BUILD.md "Settings").

    DEFAULTS  ⊕  org defaults (vigil_settings, newest version)  ⊕  a task's overrides
                                                                 (⊕ per-series detector fields, S2)

An org's row stores only what the org changed (so a new code default reaches every org that did
not override it). Every save is a new version row; the older rows are the history. A task may
override any field, but never ask for more retention than the org's ceiling.

The checks here are a LIGHT schema (types, ranges, enums, known keys). The S2 slice's
`vigil/settings.py` dataclasses (VigilSettings / DetectorConfig) take over validation when they
land: `validate` is the one seam to swap.
"""
from __future__ import annotations

import copy
import json
from typing import Any, Mapping, Optional

from sqlalchemy import text

#: Signal kinds (series.Kind) and detectors (detect/*) the settings may name.
KINDS = ("availability", "latency", "errors", "traffic", "saturation", "queue", "business", "other")
DETECTORS = ("baseline_how", "mstl", "cusum", "pelt", "counts", "latency", "errors", "saturation",
             "leak", "pattern", "peers")
ENSEMBLES = ("primary+1", "any", "majority")
#: Retention can never be set above this, by any org (DESIGN §4.3: "e.g. 7-90 days").
RETENTION_HARD_MAX_DAYS = 90
MAX_JSON_BYTES = 64 * 1024

_DETECTOR_DEFAULTS: dict[str, dict[str, Any]] = {
    "baseline_how": {"weeks": 4, "smooth": "15m", "z_open": 4, "z_hold": 2, "min_dur": "15m",
                     "merge_gap": "10m", "spread_floor_rel": 0.05},
    "mstl": {"min_history": "14d"},
    "cusum": {"k": 0.5, "h": 5},
    "pelt": {"penalty": "3*log(n)"},
    "counts": {"ratio": 0.5},
    "latency": {"min_rel": 0.2, "abs_floor": None},
    "errors": {"min_pp": 0.5, "min_ratio": 2},
    "saturation": {"limit": 0.9, "throttle": 0.25},
    "leak": {"ttl_days": 7},
    "pattern": {"corr": 0.8, "shift": 0.25},
    "peers": {"z": 4},
}
_ENABLED_BY_KIND: dict[str, tuple[str, ...]] = {
    "availability": ("baseline_how", "cusum", "pelt", "peers"),
    "latency": ("baseline_how", "latency", "pelt", "peers"),
    "errors": ("baseline_how", "errors", "pelt", "peers"),
    "traffic": ("baseline_how", "counts", "mstl", "pattern", "peers"),
    "saturation": ("saturation", "leak", "baseline_how"),
    "queue": ("baseline_how", "cusum", "leak"),
    "business": ("baseline_how", "mstl", "pattern"),
    "other": ("baseline_how",),
}


def defaults() -> dict[str, Any]:
    """The shipped defaults (a fresh copy)."""
    return {
        "detectors": {
            kind: {"enabled": list(names),
                   "params": {d: copy.deepcopy(_DETECTOR_DEFAULTS[d]) for d in names}}
            for kind, names in _ENABLED_BY_KIND.items()},
        "sensitivity": 4.0,
        "false_positives": {"fdr_q": 0.02, "ensemble": "primary+1", "hard_rules": True},
        "tier_overrides": {"0": {"sensitivity": 5.0, "min_dur": "10m"},
                           "1": {"sensitivity": 4.5, "min_dur": "10m"},
                           "2": {"sensitivity": 4.0, "min_dur": "15m"},
                           "3": {"sensitivity": 3.0, "min_dur": "30m"}},
        "health": {"weights": {"availability": 0.5, "latency": 0.2, "errors": 0.15,
                               "saturation": 0.1, "anomaly_load": 0.05},
                   "grade_cutoffs": {"healthy": 90, "watch": 75, "at_risk": 60},
                   "availability_cap": 69},
        "validator": {"engine": None, "model": None, "adjudicate": True},
        "root_cause": {"engine": None, "model": None, "auto_severity": 80, "max_per_run": 3,
                       "budget_usd": None},
        "retention": {"default_days": 21, "ceiling_days": RETENTION_HARD_MAX_DAYS},
        "parallelism": {"cap": 12, "cpu_reserve": 1},
    }


class SettingsError(ValueError):
    """A setting that is not allowed, in words naming the field."""


class VersionConflict(SettingsError):
    """Someone saved a newer version first."""


# ── merge ───────────────────────────────────────────────────────────────────────────────────

def merge(base: Mapping[str, Any], override: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """Deep merge: mappings merge key by key, everything else (lists too) replaces."""
    out = copy.deepcopy(dict(base))
    for key, value in (override or {}).items():
        if isinstance(value, Mapping) and isinstance(out.get(key), Mapping):
            out[key] = merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


# ── the light schema ────────────────────────────────────────────────────────────────────────

_NUM = (int, float)


def _num(value: Any, where: str, lo: Optional[float] = None, hi: Optional[float] = None,
         *, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if isinstance(value, bool) or not isinstance(value, _NUM):
        raise SettingsError(f"{where} must be a number")
    if lo is not None and value < lo or hi is not None and value > hi:
        raise SettingsError(f"{where} must be between {lo} and {hi}")


def _int(value: Any, where: str, lo: int, hi: int, *, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise SettingsError(f"{where} must be a whole number")
    _num(value, where, lo, hi)


def _str(value: Any, where: str, *, nullable: bool = True, max_len: int = 120) -> None:
    if value is None and nullable:
        return
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise SettingsError(f"{where} must be text of at most {max_len} characters")


def _keys(value: Any, where: str, allowed: tuple[str, ...]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise SettingsError(f"{where} must be an object")
    unknown = sorted(str(k) for k in value if k not in allowed)
    if unknown:
        raise SettingsError(f"{where} has unknown field(s): {', '.join(unknown)}")
    return value


def _duration(value: Any, where: str) -> None:
    if isinstance(value, str):
        import re

        if re.fullmatch(r"\d{1,5}[smhdw]", value):
            return
    _num(value, where, 0, 10 ** 9)


def _detectors(value: Any) -> None:
    for kind, cfg in _keys(value, "detectors", KINDS).items():
        cfg = _keys(cfg, f"detectors.{kind}", ("enabled", "params"))
        if "enabled" in cfg:
            enabled = cfg["enabled"]
            if not isinstance(enabled, list) or any(d not in DETECTORS for d in enabled):
                raise SettingsError(f"detectors.{kind}.enabled lists detectors from "
                                    f"{', '.join(DETECTORS)}")
        for det, params in _keys(cfg.get("params") or {}, f"detectors.{kind}.params",
                                 DETECTORS).items():
            if not isinstance(params, Mapping):
                raise SettingsError(f"detectors.{kind}.params.{det} must be an object")
            for name, v in params.items():
                if not isinstance(name, str) or len(name) > 40:
                    raise SettingsError(f"detectors.{kind}.params.{det} has a bad field name")
                if not (v is None or isinstance(v, (bool, int, float))
                        or (isinstance(v, str) and len(v) <= 40)):
                    raise SettingsError(f"detectors.{kind}.params.{det}.{name} must be a number, "
                                        "a flag or a short value")


_TOP = ("detectors", "sensitivity", "false_positives", "tier_overrides", "health", "validator",
        "root_cause", "retention", "parallelism")


def validate(value: Any, *, partial: bool = True) -> dict[str, Any]:
    """Check a settings object (an org's overrides when `partial`, else a merged whole). Returns
    it as plain JSON. Raises SettingsError naming the field."""
    data = _keys(value, "settings", _TOP)
    try:
        raw = json.dumps(data)
    except (TypeError, ValueError) as error:
        raise SettingsError("settings must be plain JSON") from error
    if len(raw) > MAX_JSON_BYTES:
        raise SettingsError(f"settings are larger than {MAX_JSON_BYTES // 1024} KB")
    if "detectors" in data:
        _detectors(data["detectors"])
    if "sensitivity" in data:
        _num(data["sensitivity"], "sensitivity", 0.1, 10)
    if "false_positives" in data:
        fp = _keys(data["false_positives"], "false_positives", ("fdr_q", "ensemble", "hard_rules"))
        if "fdr_q" in fp:
            _num(fp["fdr_q"], "false_positives.fdr_q", 0.0001, 0.5)
        if "ensemble" in fp and fp["ensemble"] not in ENSEMBLES:
            raise SettingsError(f"false_positives.ensemble is one of {', '.join(ENSEMBLES)}")
        if "hard_rules" in fp and not isinstance(fp["hard_rules"], bool):
            raise SettingsError("false_positives.hard_rules is true or false")
    if "tier_overrides" in data:
        for tier, cfg in _keys(data["tier_overrides"], "tier_overrides",
                               ("0", "1", "2", "3")).items():
            cfg = _keys(cfg, f"tier_overrides.{tier}", ("sensitivity", "min_dur"))
            if "sensitivity" in cfg:
                _num(cfg["sensitivity"], f"tier_overrides.{tier}.sensitivity", 0.1, 10)
            if "min_dur" in cfg:
                _duration(cfg["min_dur"], f"tier_overrides.{tier}.min_dur")
    if "health" in data:
        h = _keys(data["health"], "health", ("weights", "grade_cutoffs", "availability_cap"))
        for k, v in _keys(h.get("weights") or {}, "health.weights",
                          ("availability", "latency", "errors", "saturation",
                           "anomaly_load")).items():
            _num(v, f"health.weights.{k}", 0, 1)
        for k, v in _keys(h.get("grade_cutoffs") or {}, "health.grade_cutoffs",
                          ("healthy", "watch", "at_risk")).items():
            _num(v, f"health.grade_cutoffs.{k}", 0, 100)
        if "availability_cap" in h:
            _num(h["availability_cap"], "health.availability_cap", 0, 100, nullable=True)
    if "validator" in data:
        v = _keys(data["validator"], "validator", ("engine", "model", "adjudicate"))
        _str(v.get("engine"), "validator.engine")
        _str(v.get("model"), "validator.model")
        if "adjudicate" in v and not isinstance(v["adjudicate"], bool):
            raise SettingsError("validator.adjudicate is true or false")
    if "root_cause" in data:
        rc = _keys(data["root_cause"], "root_cause",
                   ("engine", "model", "auto_severity", "max_per_run", "budget_usd"))
        _str(rc.get("engine"), "root_cause.engine")
        _str(rc.get("model"), "root_cause.model")
        if "auto_severity" in rc:
            _int(rc["auto_severity"], "root_cause.auto_severity", 0, 100)
        if "max_per_run" in rc:
            _int(rc["max_per_run"], "root_cause.max_per_run", 0, 50)
        if "budget_usd" in rc:
            _num(rc["budget_usd"], "root_cause.budget_usd", 0, 100_000, nullable=True)
    if "retention" in data:
        r = _keys(data["retention"], "retention", ("default_days", "ceiling_days"))
        if "default_days" in r:
            _int(r["default_days"], "retention.default_days", 1, RETENTION_HARD_MAX_DAYS)
        if "ceiling_days" in r:
            _int(r["ceiling_days"], "retention.ceiling_days", 1, RETENTION_HARD_MAX_DAYS)
    if "parallelism" in data:
        p = _keys(data["parallelism"], "parallelism", ("cap", "cpu_reserve"))
        if "cap" in p:
            _int(p["cap"], "parallelism.cap", 1, 20)
        if "cpu_reserve" in p:
            _int(p["cpu_reserve"], "parallelism.cpu_reserve", 0, 64)
    out = json.loads(raw)
    if not partial:
        _whole(out)
    return out


def _whole(merged: Mapping[str, Any]) -> None:
    """Rules across fields, on the merged result."""
    r = merged.get("retention") or {}
    if int(r.get("default_days", 0)) > int(r.get("ceiling_days", 0)):
        raise SettingsError("retention.default_days cannot be above retention.ceiling_days")
    c = (merged.get("health") or {}).get("grade_cutoffs") or {}
    if c and not (c.get("healthy", 0) >= c.get("watch", 0) >= c.get("at_risk", 0)):
        raise SettingsError("health.grade_cutoffs must go healthy ≥ watch ≥ at_risk")


# ── persistence ─────────────────────────────────────────────────────────────────────────────

def _row(r: Any) -> dict[str, Any]:
    return {"version": int(r["version"]), "settings": dict(r["settings"] or {}),
            "updated_by": r["updated_by"],
            "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None}


def get_org(connection: Any, org_id: str) -> dict[str, Any]:
    """The org's own overrides, newest version ({version: 0, settings: {}} when none)."""
    r = connection.execute(text(
        "SELECT version, settings, updated_by, updated_at FROM vigil_settings "
        "WHERE org_id = :o ORDER BY version DESC LIMIT 1"), {"o": org_id}).mappings().first()
    if r is None:
        return {"version": 0, "settings": {}, "updated_by": None, "updated_at": None}
    return _row(r)


def history(connection: Any, org_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
    rows = connection.execute(text(
        "SELECT version, settings, updated_by, updated_at FROM vigil_settings "
        "WHERE org_id = :o ORDER BY version DESC LIMIT :l"),
        {"o": org_id, "l": max(1, min(int(limit), 500))}).mappings().all()
    return [_row(r) for r in rows]


def put_org(connection: Any, org_id: str, settings: Any, *, actor: str,
            expected_version: Optional[int] = None) -> dict[str, Any]:
    """Save the org's overrides as a new version. `expected_version` (the version the editor
    read) refuses a save over someone else's newer one."""
    overrides = validate(settings, partial=True)
    validate(merge(defaults(), overrides), partial=False)
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                       {"k": f"vigil.settings:{org_id}"})
    current = get_org(connection, org_id)["version"]
    if expected_version is not None and int(expected_version) != current:
        raise VersionConflict(f"the settings were changed (now version {current}); reload them")
    version = current + 1
    connection.execute(text(
        "INSERT INTO vigil_settings (org_id, version, settings, updated_by) "
        "VALUES (:o, :v, CAST(:s AS jsonb), :a)"),
        {"o": org_id, "v": version, "s": json.dumps(overrides), "a": str(actor)[:200]})
    return get_org(connection, org_id)


def effective(connection: Any, org_id: str,
              task_overrides: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """DEFAULTS ⊕ the org's overrides ⊕ a task's. A task may not raise retention above the org's
    ceiling or move the ceiling itself."""
    org = get_org(connection, org_id)["settings"]
    merged = merge(defaults(), org)
    if task_overrides:
        task = validate(task_overrides, partial=True)
        if "ceiling_days" in (task.get("retention") or {}):
            raise SettingsError("a task cannot change the retention ceiling; the org admin sets it")
        asked = (task.get("retention") or {}).get("default_days")
        ceiling = int(merged["retention"]["ceiling_days"])
        if asked is not None and int(asked) > ceiling:
            raise SettingsError(f"a task can keep its data at most {ceiling} days (the org's "
                                "ceiling)")
        merged = merge(merged, task)
    validate(merged, partial=False)
    return merged


def retention_days(connection: Any, org_id: str, requested: Optional[int] = None) -> int:
    """How long a run's folder is kept: the task's ask (≤ the org ceiling), else the org default."""
    r = effective(connection, org_id)["retention"]
    if requested is None:
        return int(r["default_days"])
    if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
        raise SettingsError("retention days must be a whole number of at least 1")
    if requested > int(r["ceiling_days"]):
        raise SettingsError(f"a task can keep its data at most {r['ceiling_days']} days (the "
                            "org's ceiling)")
    return requested
