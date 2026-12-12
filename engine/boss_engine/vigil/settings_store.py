"""Vigil settings: org defaults in Postgres (configuration), validated JSON, with history
(BOSSAPP-1675; BUILD.md "Settings").

    DEFAULTS  ⊕  org defaults (vigil_settings, newest version)  ⊕  a task's overrides
                                                                 (⊕ per-series overrides)

ONE SHAPE. The JSON stored here is exactly ``vigil.settings.VigilSettings.to_dict()`` (or any
subset of it): the S2 dataclasses are the single source of truth, with the parameter registry
and the plain-words docs the settings screen shows. ``validate`` runs them, so a setting the
detectors would refuse is refused when it is saved, not when a run starts.

An org's row stores only what the org changed (so a new code default reaches every org that did
not override it). Every save is a new version row; the older rows are the history. A task may
override any field, but never ask for more retention than the org's ceiling. The validator's and
root-cause agent's engine and model are checked against the install (``vigil.engines``) on save.
"""
from __future__ import annotations

import copy
import json
from typing import Any, Mapping, Optional

from sqlalchemy import text

from . import settings as vs

#: Retention can never be set above this, by any org (DESIGN §4.3: "e.g. 7-90 days").
RETENTION_HARD_MAX_DAYS = vs.RETENTION_HARD_MAX_DAYS
MAX_JSON_BYTES = 64 * 1024


def defaults() -> dict[str, Any]:
    """The shipped defaults (a fresh copy), in the stored shape."""
    return vs.VigilSettings().to_dict()


class SettingsError(ValueError):
    """A setting that is not allowed, in words naming the field."""

    def __init__(self, message: str, problems: Optional[list[str]] = None) -> None:
        super().__init__(message)
        self.problems = list(problems or [message])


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


# ── validation: the S2 dataclasses ──────────────────────────────────────────────────────────

def _plain(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise SettingsError("settings must be an object")
    try:
        raw = json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise SettingsError("settings must be plain JSON") from error
    if len(raw) > MAX_JSON_BYTES:
        raise SettingsError(f"settings are larger than {MAX_JSON_BYTES // 1024} KB")
    return json.loads(raw)


_FREE_FORM = ("series_overrides",)


def _types(value: Any, tmpl: Any, path: str, problems: list[str]) -> None:
    """Every leaf has its default's JSON type: a number is never a flag (``True`` is not a
    sensitivity), a flag is never a number, text is text."""
    if isinstance(tmpl, Mapping) and isinstance(value, Mapping):
        for k, v in value.items():
            here = f"{path}.{k}" if path else str(k)
            if here in _FREE_FORM:
                continue
            sub = tmpl.get(k)
            if sub is None and path == "tiers":
                sub = {"sensitivity": 1.0, "min_dur_s": 1}
            if sub is not None:
                _types(v, sub, here, problems)
        return
    if isinstance(tmpl, bool):
        if not isinstance(value, bool):
            problems.append(f"{path}: must be true or false")
    elif isinstance(tmpl, (int, float)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            problems.append(f"{path}: must be a number")
    elif isinstance(tmpl, str):
        if not isinstance(value, str):
            problems.append(f"{path}: must be text")


def to_settings(value: Optional[Mapping[str, Any]],
                base: Optional[vs.VigilSettings] = None) -> vs.VigilSettings:
    """``value`` (any subset of the stored shape) applied to ``base`` (the shipped defaults)."""
    try:
        return (base or vs.VigilSettings()).merged(dict(value or {}))
    except vs.SettingsError as error:
        raise SettingsError(str(error), error.problems) from None


def validate(value: Any, *, partial: bool = True, check_engines: bool = False,
             **engine_kw: Any) -> dict[str, Any]:
    """Check a settings object (an org's overrides when ``partial``, else a merged whole) with the
    S2 dataclasses. Returns it as plain JSON. Raises SettingsError naming every bad field.
    ``check_engines``: also check the agents' engines and models against this install."""
    data = _plain(value)
    problems: list[str] = []
    _types(data, defaults(), "", problems)
    if problems:
        raise SettingsError("invalid Vigil settings: " + "; ".join(problems), problems)
    full = to_settings(data)
    if not partial and full.to_dict() != data:
        # A whole document must be complete and canonical: every field, nothing extra.
        raise SettingsError("settings: a whole settings document must have every field "
                            "(merge the org's overrides onto defaults())")
    if check_engines:
        from . import engines

        problems = engines.problems_in(data, **engine_kw)
        if problems:
            raise SettingsError("; ".join(problems), problems)
    return data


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
            expected_version: Optional[int] = None, check_engines: bool = True,
            **engine_kw: Any) -> dict[str, Any]:
    """Save the org's overrides as a new version. `expected_version` (the version the editor
    read) refuses a save over someone else's newer one. The agents' engines and models are
    checked against this install (`check_engines=False` for a change that does not touch them:
    feedback's per-series tuning, which must not fail on an engine that is offline today)."""
    overrides = validate(settings, partial=True, check_engines=check_engines, **engine_kw)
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


def check_task_overrides(org: vs.VigilSettings, task_overrides: Mapping[str, Any]) -> dict:
    """A task's overrides, checked against the org: never more retention than the org's ceiling,
    never the ceiling itself."""
    task = validate(task_overrides)
    if "ceiling_days" in (task.get("retention") or {}):
        raise SettingsError("a task cannot change the retention ceiling; the org admin sets it")
    asked = (task.get("retention") or {}).get("default_days")
    ceiling = int(org.retention.ceiling_days)
    if asked is not None and (isinstance(asked, bool) or not isinstance(asked, int)
                              or int(asked) > ceiling):
        raise SettingsError(f"a task can keep its data at most {ceiling} days (the org's "
                            "ceiling)")
    to_settings(task, org)
    return task


def resolved(connection: Any, org_id: str,
             task_overrides: Optional[Mapping[str, Any]] = None) -> vs.VigilSettings:
    """DEFAULTS ⊕ the org's overrides ⊕ a task's, as the detectors take them."""
    org = to_settings(get_org(connection, org_id)["settings"])
    if not task_overrides:
        return org
    return to_settings(check_task_overrides(org, task_overrides), org)


def effective(connection: Any, org_id: str,
              task_overrides: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """The merged settings as JSON (``VigilSettings.to_dict()``)."""
    return resolved(connection, org_id, task_overrides).to_dict()


def retention_days(connection: Any, org_id: str, requested: Optional[int] = None) -> int:
    """How long a run's folder is kept: the task's ask (≤ the org ceiling), else the org default."""
    r = resolved(connection, org_id).retention
    if requested is None:
        return int(r.default_days)
    if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
        raise SettingsError("retention days must be a whole number of at least 1")
    if requested > int(r.ceiling_days):
        raise SettingsError(f"a task can keep its data at most {r.ceiling_days} days (the "
                            "org's ceiling)")
    return requested
