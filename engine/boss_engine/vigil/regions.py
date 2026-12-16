"""The region catalogue: regions, groups and their rules, discovery, and selector resolution
(BOSSAPP-1675; DESIGN §3).

A region is any location dimension the customer uses (a cloud region, cell, zone, stamp). Its
groups are many-to-many; its tier (0 critical … 3 low/build-out) sets run order and thresholds;
its traffic weight is refreshed by each run; a retired region is never collected.

GROUP RULES assign groups so hundreds of regions need no hand-tagging:
    {"kind": "regex",       "pattern": "^eu-"}                key matches
    {"kind": "label",       "label": "geo", "equals": "eu"}   (or "in": [...]) a region label
    {"kind": "top_traffic", "n": 6}                           the N heaviest non-retired regions
    {"kind": "status",      "in": ["building"]}               by status
A group without a rule is assigned by hand only. MANUAL EDITS WIN: a field a person set
(`manual_fields`: groups, tier, display_name, status) is never changed by a rule or discovery.
A region's tier follows its groups (the first group by sort, then name) unless set by hand. Its TIMEZONE (an
IANA name, default UTC; detection models weekly seasonality and DST in local time) follows the
first ruled group, by sort then name, that names one, unless set by hand.

RESTRICTED GROUPS (DESIGN §10): a region in a restricted group, and the group itself, is visible
only to a caller holding vigil:restricted_read; `may_see_restricted=False` hides them from every
read here, the selector included. A run whose scope includes a restricted group is flagged
(vigil_runs.restricted) and its manifest and files need the same permission. ENFORCED ONLY WITH
IDENTITY ON: the API decides `may_see_restricted` from the verified caller; with identity off there
is no caller to check and every reader sees every region (routers/vigil.py).

Configuration, not customer data: it lives in Postgres (vigil_regions, vigil_region_groups).
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Iterable, Mapping, Optional

from sqlalchemy import text

STATUSES = ("active", "building", "draining", "retired")
MANUAL_FIELDS = ("groups", "tier", "display_name", "status", "timezone")
RULE_KINDS = ("regex", "label", "top_traffic", "status", "launched_within", "list", "others")
KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
GROUP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+-]{0,63}$")
MAX_REGIONS = 5000


class RegionError(ValueError):
    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


# ── validation ──────────────────────────────────────────────────────────────────────────────

def _key(value: Any) -> str:
    text_ = str(value or "").strip()
    if not KEY_RE.fullmatch(text_):
        raise RegionError(f"region key {text_[:60]!r} must be 1-128 letters, digits, '.', '_', "
                          "':' or '-'")
    return text_


def _group_name(value: Any) -> str:
    text_ = str(value or "").strip()
    if not GROUP_RE.fullmatch(text_):
        raise RegionError(f"group name {text_[:60]!r} must be 1-64 letters, digits, spaces or "
                          "'._+-'")
    return text_


def _tier(value: Any, *, nullable: bool = False) -> Optional[int]:
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 3:
        raise RegionError("priority is 0 (critical), 1 (high), 2 (normal) or 3 (low/build-out)")
    return value


def _timezone(value: Any, *, nullable: bool = False) -> Optional[str]:
    """An IANA timezone name, checked with zoneinfo (`Europe/Dublin`, `UTC`)."""
    if value is None and nullable:
        return None
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    name = str(value or "").strip()
    if not name or len(name) > 64 or ".." in name or name.startswith("/"):
        raise RegionError(f"timezone {name[:60]!r} is not an IANA timezone name")
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise RegionError(f"timezone {name[:60]!r} is not an IANA timezone name") from None
    return name


def _status(value: Any) -> str:
    if value not in STATUSES:
        raise RegionError(f"status is one of {', '.join(STATUSES)}")
    return str(value)


def _labels(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping) or len(value) > 50:
        raise RegionError("labels are an object of at most 50 name: value pairs")
    out = {}
    for k, v in value.items():
        if not isinstance(k, str) or not 0 < len(k) <= 64 or not isinstance(v, (str, int, float)):
            raise RegionError("each label is a short name with a text or number value")
        out[k] = str(v)[:200]
    return out


def validate_rule(rule: Any) -> Optional[dict[str, Any]]:
    """A group's rule, checked (None: assigned by hand only)."""
    if rule is None:
        return None
    if not isinstance(rule, Mapping):
        raise RegionError("a rule is an object with a kind")
    kind = rule.get("kind")
    if kind not in RULE_KINDS:
        raise RegionError(f"rule kind is one of {', '.join(RULE_KINDS)}")
    if kind == "regex":
        pattern = rule.get("pattern")
        if not isinstance(pattern, str) or not 0 < len(pattern) <= 200:
            raise RegionError("a regex rule has a pattern of at most 200 characters")
        try:
            re.compile(pattern)
        except re.error as error:
            raise RegionError(f"the rule's pattern is not a valid regex: {error}") from None
        return {"kind": kind, "pattern": pattern}
    if kind == "label":
        label = rule.get("label")
        if not isinstance(label, str) or not 0 < len(label) <= 64:
            raise RegionError("a label rule names the label")
        if "equals" in rule:
            return {"kind": kind, "label": label, "equals": str(rule["equals"])[:200]}
        values = rule.get("in")
        if not isinstance(values, list) or not values or len(values) > 200:
            raise RegionError("a label rule has `equals` or a non-empty `in` list")
        return {"kind": kind, "label": label, "in": [str(v)[:200] for v in values]}
    if kind == "launched_within":
        label = rule.get("label", "launched")
        days = rule.get("days")
        if not isinstance(label, str) or not 0 < len(label) <= 64:
            raise RegionError("a launched_within rule names the label holding the launch date")
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 3650:
            raise RegionError("a launched_within rule has days between 1 and 3650")
        return {"kind": kind, "label": label, "days": days}
    if kind == "list":
        keys = rule.get("keys")
        if not isinstance(keys, list) or not keys or len(keys) > MAX_REGIONS:
            raise RegionError("a list rule names its regions in `keys`")
        return {"kind": kind, "keys": sorted({_key(k) for k in keys})}
    if kind == "others":
        return {"kind": kind}
    if kind == "top_traffic":
        n = rule.get("n")
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 1000:
            raise RegionError("a top_traffic rule has n between 1 and 1000")
        return {"kind": kind, "n": n}
    values = rule.get("in")
    if not isinstance(values, list) or not values or any(v not in STATUSES for v in values):
        raise RegionError(f"a status rule lists statuses from {', '.join(STATUSES)}")
    return {"kind": kind, "in": list(values)}


def _rule_json(rule: Any) -> Optional[str]:
    """The rule as JSON for the column, SQL NULL (never JSON null) for none."""
    checked = validate_rule(rule)
    return None if checked is None else json.dumps(checked)


# ── reads ───────────────────────────────────────────────────────────────────────────────────

def _restricted_names(connection: Any, org_id: str) -> set[str]:
    return set(connection.execute(text(
        "SELECT name FROM vigil_region_groups WHERE org_id = :o AND restricted"),
        {"o": org_id}).scalars().all())


def _region(r: Mapping[str, Any]) -> dict[str, Any]:
    return {"key": r["key"], "display_name": r["display_name"], "tier": int(r["tier"]),
            "status": r["status"], "traffic_weight": float(r["traffic_weight"]),
            "groups": list(r["groups"] or []), "manual_fields": list(r["manual_fields"] or []),
            "labels": dict(r["labels"] or {}), "timezone": r["timezone"], "source": r["source"],
            "last_seen_at": r["last_seen_at"].isoformat() if r["last_seen_at"] else None,
            "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None}


def _all_regions(connection: Any, org_id: str) -> list[dict[str, Any]]:
    rows = connection.execute(text(
        "SELECT key, display_name, tier, status, traffic_weight, groups, manual_fields, labels, "
        "timezone, source, last_seen_at, updated_at FROM vigil_regions WHERE org_id = :o ORDER BY key"),
        {"o": org_id}).mappings().all()
    return [_region(r) for r in rows]


def _visible(regions: list[dict], restricted: set[str], may_see_restricted: bool) -> list[dict]:
    if may_see_restricted or not restricted:
        return regions
    out = []
    for r in regions:
        if restricted & set(r["groups"]):
            continue
        out.append(r)
    return out


def list_regions(connection: Any, org_id: str, *, may_see_restricted: bool,
                 include_retired: bool = True) -> list[dict[str, Any]]:
    regions = _visible(_all_regions(connection, org_id), _restricted_names(connection, org_id),
                       may_see_restricted)
    if not include_retired:
        regions = [r for r in regions if r["status"] != "retired"]
    return order(regions)


def get_region(connection: Any, org_id: str, key: str, *, may_see_restricted: bool
               ) -> Optional[dict[str, Any]]:
    found = [r for r in list_regions(connection, org_id, may_see_restricted=may_see_restricted)
             if r["key"] == key]
    return found[0] if found else None


def _group(r: Mapping[str, Any]) -> dict[str, Any]:
    return {"name": r["name"], "tier": None if r["tier"] is None else int(r["tier"]),
            "restricted": bool(r["restricted"]), "rule": r["rule"], "sort": int(r["sort"]),
            "timezone": r["timezone"],
            "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None}


def list_groups(connection: Any, org_id: str, *, may_see_restricted: bool) -> list[dict]:
    rows = connection.execute(text(
        "SELECT name, tier, restricted, rule, sort, timezone, updated_at FROM vigil_region_groups "
        "WHERE org_id = :o ORDER BY sort, name"), {"o": org_id}).mappings().all()
    return [_group(r) for r in rows if may_see_restricted or not r["restricted"]]


def order(regions: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Run order: tier, then traffic weight (heaviest first), then key."""
    return sorted((dict(r) for r in regions),
                  key=lambda r: (int(r["tier"]), -float(r["traffic_weight"]), str(r["key"])))


# ── region writes ───────────────────────────────────────────────────────────────────────────

def _known_groups(connection: Any, org_id: str) -> set[str]:
    return set(connection.execute(text(
        "SELECT name FROM vigil_region_groups WHERE org_id = :o"), {"o": org_id}).scalars())


def _check_groups(connection: Any, org_id: str, groups: Any) -> list[str]:
    if not isinstance(groups, list) or len(groups) > 50:
        raise RegionError("groups is a list of at most 50 group names")
    names = sorted({_group_name(g) for g in groups})
    unknown = sorted(set(names) - _known_groups(connection, org_id))
    if unknown:
        raise RegionError(f"no such group: {', '.join(unknown)}", 404)
    return names


def create_region(connection: Any, org_id: str, body: Mapping[str, Any], *,
                  source: str = "manual") -> dict[str, Any]:
    key = _key(body.get("key"))
    count = connection.execute(text("SELECT count(*) FROM vigil_regions WHERE org_id = :o"),
                               {"o": org_id}).scalar()
    if int(count or 0) >= MAX_REGIONS:
        raise RegionError(f"an org has at most {MAX_REGIONS} regions")
    manual = [f for f in MANUAL_FIELDS if f in body and source == "manual"]
    groups = _check_groups(connection, org_id, body.get("groups") or [])
    tier = _tier(body.get("tier", 2))
    display = str(body.get("display_name") or key).strip()[:200] or key
    status = _status(body.get("status", "active"))
    zone = _timezone(body.get("timezone", "UTC"))
    weight = body.get("traffic_weight", 0)
    if isinstance(weight, bool) or not isinstance(weight, (int, float)) or weight < 0:
        raise RegionError("traffic_weight is a number of at least 0")
    made = connection.execute(text(
        "INSERT INTO vigil_regions (org_id, key, display_name, tier, status, traffic_weight, "
        "groups, manual_fields, labels, timezone, source) VALUES (:o, :k, :d, :t, :s, :w, :g, "
        ":m, CAST(:l AS jsonb), :z, :src) ON CONFLICT (org_id, key) DO NOTHING RETURNING key"),
        {"o": org_id, "k": key, "d": display, "t": tier, "s": status, "w": float(weight),
         "g": groups, "m": manual, "l": json.dumps(_labels(body.get("labels"))), "z": zone,
         "src": source}).first()
    if made is None:
        raise RegionError(f"region {key} already exists", 409)
    return _region(connection.execute(text(
        "SELECT key, display_name, tier, status, traffic_weight, groups, manual_fields, labels, "
        "timezone, source, last_seen_at, updated_at FROM vigil_regions WHERE org_id = :o AND key = :k"),
        {"o": org_id, "k": key}).mappings().one())


def update_region(connection: Any, org_id: str, key: str, body: Mapping[str, Any], *,
                  may_see_restricted: bool) -> Optional[dict[str, Any]]:
    """A person's edit: each field set here becomes manual (rules leave it alone). Setting
    `manual_fields` explicitly (e.g. []) hands fields back to the rules."""
    current = get_region(connection, org_id, key, may_see_restricted=may_see_restricted)
    if current is None:
        return None
    sets, args = [], {"o": org_id, "k": key}
    manual = set(current["manual_fields"])
    if "display_name" in body:
        sets.append("display_name = :d")
        args["d"] = str(body["display_name"] or key).strip()[:200] or key
        manual.add("display_name")
    if "tier" in body:
        sets.append("tier = :t")
        args["t"] = _tier(body["tier"])
        manual.add("tier")
    if "status" in body:
        sets.append("status = :s")
        args["s"] = _status(body["status"])
        manual.add("status")
    if "groups" in body:
        sets.append("groups = :g")
        args["g"] = _check_groups(connection, org_id, body["groups"])
        manual.add("groups")
    if "timezone" in body:
        sets.append("timezone = :z")
        args["z"] = _timezone(body["timezone"])
        manual.add("timezone")
    if "labels" in body:
        sets.append("labels = CAST(:l AS jsonb)")
        args["l"] = json.dumps(_labels(body["labels"]))
    if "traffic_weight" in body:
        w = body["traffic_weight"]
        if isinstance(w, bool) or not isinstance(w, (int, float)) or w < 0:
            raise RegionError("traffic_weight is a number of at least 0")
        sets.append("traffic_weight = :w")
        args["w"] = float(w)
    if "manual_fields" in body:
        given = body["manual_fields"]
        if not isinstance(given, list) or any(f not in MANUAL_FIELDS for f in given):
            raise RegionError(f"manual_fields lists fields from {', '.join(MANUAL_FIELDS)}")
        manual = set(given)
    sets.append("manual_fields = :m")
    args["m"] = sorted(manual)
    sets.append("updated_at = now()")
    connection.execute(text(f"UPDATE vigil_regions SET {', '.join(sets)} "
                            "WHERE org_id = :o AND key = :k"), args)
    return get_region(connection, org_id, key, may_see_restricted=True)


def delete_region(connection: Any, org_id: str, key: str, *, may_see_restricted: bool) -> bool:
    if get_region(connection, org_id, key, may_see_restricted=may_see_restricted) is None:
        return False
    connection.execute(text("DELETE FROM vigil_regions WHERE org_id = :o AND key = :k"),
                       {"o": org_id, "k": key})
    return True


def set_traffic_weights(connection: Any, org_id: str, weights: Mapping[str, float]) -> int:
    """A run's refreshed weights (last 4 weeks of request volume). Unknown keys are ignored."""
    n = 0
    for key, w in weights.items():
        if isinstance(w, bool) or not isinstance(w, (int, float)) or w < 0:
            raise RegionError("traffic weights are numbers of at least 0")
        n += connection.execute(text(
            "UPDATE vigil_regions SET traffic_weight = :w, updated_at = now() "
            "WHERE org_id = :o AND key = :k"), {"o": org_id, "k": str(key), "w": float(w)}
        ).rowcount or 0
    return n


def relative_weights(current: Mapping[str, float], live: Iterable[str],
                     measured: Mapping[str, float]) -> dict[str, float]:
    """Pure: every live region's traffic weight as its SHARE of the fleet's traffic (0..1, 3
    decimals), never an absolute rate. ``measured`` is one run's traffic for the regions it
    collected (any unit: only their ratios are used); ``current`` the catalogue's weights.

    The run's regions keep, together, the share of the fleet they held before (normalised), and
    divide it by what was measured; a region the run did not cover keeps its share. With no
    share known yet for the run's regions (a first run), they are assumed to hold their part of
    the fleet by count."""
    live = [k for k in dict.fromkeys(live)]
    got = {k: float(v) for k, v in measured.items()
           if k in live and not isinstance(v, bool) and isinstance(v, (int, float)) and v > 0}
    total_now = sum(max(0.0, float(current.get(k) or 0)) for k in live)
    share = {k: (max(0.0, float(current.get(k) or 0)) / total_now if total_now > 0 else 0.0)
             for k in live}
    if not got:
        return {k: round(v, 3) for k, v in share.items()}
    held = sum(share[k] for k in got)
    if held <= 0:
        held = len(got) / len(live)
        rest = 1.0 - held
        others = [k for k in live if k not in got]
        other_total = sum(share[k] for k in others)
        for k in others:      # the rest of the fleet keeps its ratios, in what is left
            share[k] = share[k] / other_total * rest if other_total > 0 else rest / len(others)
    run_total = sum(got.values())
    for k, v in got.items():
        share[k] = held * v / run_total
    return {k: round(v, 3) for k, v in share.items()}


def refresh_traffic(connection: Any, org_id: str, measured: Mapping[str, float]) -> dict:
    """A run's measured traffic per region becomes each region's RELATIVE traffic weight (its
    share of the fleet, relative_weights). No absolute traffic value is ever written to the
    catalogue: business volumes stay in the run's folder, under its retention. The group rules
    (Top N by traffic) are then applied again."""
    regions = [r for r in _all_regions(connection, org_id) if r["status"] != "retired"]
    if not regions or not any(isinstance(v, (int, float)) and v > 0 for v in measured.values()):
        return {"updated": 0, "rules": {"changed": 0, "regions": []}}
    weights = relative_weights({r["key"]: r["traffic_weight"] for r in regions},
                               [r["key"] for r in regions], measured)
    updated = set_traffic_weights(connection, org_id, weights)
    return {"updated": updated, "rules": apply_rules(connection, org_id)}


# ── sample fleets (editable starting points; no org's own names ship) ──────────────────────

#: The sample rules a person starts a fleet from (DESIGN-team-packs §5a). Every one is editable;
#: none is created unless a person adds it.
SAMPLE_RULES: tuple[dict[str, Any], ...] = (
    {"key": "traffic_rank", "label": "By traffic rank",
     "rule": {"kind": "top_traffic", "n": 6}},
    {"key": "launch_age", "label": "By launch age",
     "rule": {"kind": "launched_within", "label": "launched", "days": 180}},
    {"key": "compliance", "label": "By compliance attribute",
     "rule": {"kind": "label", "label": "compliance", "in": ["restricted"]}},
    {"key": "geography", "label": "By geography prefix",
     "rule": {"kind": "regex", "pattern": "^eu-"}},
    {"key": "explicit", "label": "Explicit list",
     "rule": {"kind": "list", "keys": ["eu-west-1", "us-east-1"]}},
)

#: The neutral sample fleets: priority (the tier column), run order (sort) and rule.
SAMPLE_FLEETS: tuple[dict[str, Any], ...] = (
    {"name": "Highest traffic", "tier": 0, "sort": 0, "restricted": False,
     "rule": {"kind": "top_traffic", "n": 6},
     "why": "the six regions with the largest share of traffic"},
    {"name": "Newest regions", "tier": 2, "sort": 1, "restricted": False,
     "rule": {"kind": "launched_within", "label": "launched", "days": 180},
     "why": "regions launched in the last 180 days (their `launched` label)"},
    {"name": "Restricted", "tier": 1, "sort": 2, "restricted": True,
     "rule": {"kind": "label", "label": "compliance", "in": ["restricted"]},
     "why": "regions whose `compliance` label is restricted; only people cleared for "
            "restricted regions see them"},
    {"name": "All other regions", "tier": 2, "sort": 3, "restricted": False,
     "rule": {"kind": "others"}, "why": "every region no other fleet's rule placed"},
)


def samples() -> dict[str, Any]:
    return {"rules": [dict(r) for r in SAMPLE_RULES], "fleets": [dict(f) for f in SAMPLE_FLEETS]}


# ── groups ──────────────────────────────────────────────────────────────────────────────────

def create_group(connection: Any, org_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
    name = _group_name(body.get("name"))
    restricted = body.get("restricted", False)
    sort = body.get("sort", 0)
    if not isinstance(restricted, bool):
        raise RegionError("restricted is true or false")
    if isinstance(sort, bool) or not isinstance(sort, int):
        raise RegionError("sort is a whole number")
    made = connection.execute(text(
        "INSERT INTO vigil_region_groups (org_id, name, tier, restricted, rule, sort, timezone) "
        "VALUES (:o, :n, :t, :r, CAST(:rule AS jsonb), :s, :z) ON CONFLICT DO NOTHING "
        "RETURNING name"),
        {"o": org_id, "n": name, "t": _tier(body.get("tier"), nullable=True), "r": restricted,
         "z": _timezone(body.get("timezone"), nullable=True),
         "rule": _rule_json(body.get("rule")), "s": sort}).first()
    if made is None:
        raise RegionError(f"group {name} already exists", 409)
    return _get_group(connection, org_id, name)


def _get_group(connection: Any, org_id: str, name: str) -> Optional[dict[str, Any]]:
    r = connection.execute(text(
        "SELECT name, tier, restricted, rule, sort, timezone, updated_at FROM vigil_region_groups "
        "WHERE org_id = :o AND name = :n"), {"o": org_id, "n": name}).mappings().first()
    return _group(r) if r else None


def update_group(connection: Any, org_id: str, name: str, body: Mapping[str, Any], *,
                 may_see_restricted: bool) -> Optional[dict[str, Any]]:
    current = _get_group(connection, org_id, name)
    if current is None or (current["restricted"] and not may_see_restricted):
        return None
    sets, args = ["updated_at = now()"], {"o": org_id, "n": name}
    if "tier" in body:
        sets.append("tier = :t")
        args["t"] = _tier(body["tier"], nullable=True)
    if "restricted" in body:
        if not isinstance(body["restricted"], bool):
            raise RegionError("restricted is true or false")
        sets.append("restricted = :r")
        args["r"] = body["restricted"]
    if "rule" in body:
        sets.append("rule = CAST(:rule AS jsonb)")
        args["rule"] = _rule_json(body["rule"])
    if "timezone" in body:
        sets.append("timezone = :z")
        args["z"] = _timezone(body["timezone"], nullable=True)
    if "sort" in body:
        if isinstance(body["sort"], bool) or not isinstance(body["sort"], int):
            raise RegionError("sort is a whole number")
        sets.append("sort = :s")
        args["s"] = body["sort"]
    connection.execute(text(f"UPDATE vigil_region_groups SET {', '.join(sets)} "
                            "WHERE org_id = :o AND name = :n"), args)
    return _get_group(connection, org_id, name)


def delete_group(connection: Any, org_id: str, name: str, *, may_see_restricted: bool) -> bool:
    current = _get_group(connection, org_id, name)
    if current is None or (current["restricted"] and not may_see_restricted):
        return False
    connection.execute(text("UPDATE vigil_regions SET groups = array_remove(groups, :n), "
                            "updated_at = now() WHERE org_id = :o AND :n = ANY(groups)"),
                       {"o": org_id, "n": name})
    connection.execute(text("DELETE FROM vigil_region_groups WHERE org_id = :o AND name = :n"),
                       {"o": org_id, "n": name})
    return True


# ── rules ───────────────────────────────────────────────────────────────────────────────────

def _launched(value: Any) -> Optional[float]:
    """A launch date label (YYYY-MM-DD, an ISO time, or epoch seconds) as epoch seconds."""
    from datetime import datetime, timezone

    text_ = str(value or "").strip()
    if not text_:
        return None
    try:
        return float(text_)
    except ValueError:
        pass
    try:
        got = datetime.fromisoformat(text_.replace("Z", "+00:00"))
    except ValueError:
        return None
    if got.tzinfo is None:
        got = got.replace(tzinfo=timezone.utc)
    return got.timestamp()


def _matches(rule: Mapping[str, Any], region: Mapping[str, Any], top: set[str],
             now: float = 0.0) -> bool:
    kind = rule.get("kind")
    if kind == "launched_within":
        at = _launched((region.get("labels") or {}).get(rule.get("label", "launched")))
        return at is not None and 0 <= now - at <= int(rule["days"]) * 86400
    if kind == "list":
        return region["key"] in set(rule.get("keys") or [])
    if kind == "regex":
        return re.search(rule["pattern"], region["key"]) is not None
    if kind == "label":
        value = (region.get("labels") or {}).get(rule["label"])
        if value is None:
            return False
        return value == rule["equals"] if "equals" in rule else value in rule["in"]
    if kind == "top_traffic":
        return region["key"] in top
    if kind == "status":
        return region["status"] in rule["in"]
    return False


def plan_rules(regions: list[Mapping[str, Any]], groups: list[Mapping[str, Any]],
               now: Optional[float] = None) -> dict[str, dict[str, Any]]:
    """Pure: {region key: {groups, tier}} the rules give each region whose fields are not manual.
    Groups without a rule keep their hand-made members. An ``others`` rule takes every region
    no other rule placed ("All other regions")."""
    import time as _time

    now = _time.time() if now is None else float(now)
    ruled = [g for g in groups if g.get("rule")]
    ruled_names = {g["name"] for g in ruled}
    ruled_sorted = sorted(ruled, key=lambda g: (int(g.get("sort") or 0), g["name"]))
    by_priority = sorted(groups, key=lambda g: (int(g.get("sort") or 0), g["name"]))
    live = order([r for r in regions if r["status"] != "retired"])
    top_sets: dict[str, set[str]] = {}
    for g in ruled:
        if g["rule"]["kind"] == "top_traffic":
            top_sets[g["name"]] = {r["key"] for r in sorted(
                live, key=lambda r: (-float(r["traffic_weight"]), r["key"]))[:g["rule"]["n"]]}
    out: dict[str, dict[str, Any]] = {}
    for r in regions:
        manual = set(r.get("manual_fields") or [])
        change: dict[str, Any] = {}
        if "groups" not in manual:
            kept = [n for n in r["groups"] if n not in ruled_names]
            got = [g["name"] for g in ruled if g["rule"]["kind"] != "others"
                   and _matches(g["rule"], r, top_sets.get(g["name"], set()), now)]
            # The ``others`` catch-all takes a region no rule placed, EXCEPT a discovered region
            # held in a group a person chose for it (a group without a rule, such as the
            # discovery's "Discovered <date>" or "Newly discovered"): never without asking.
            held = r.get("source") == "discovered" and bool(kept)
            if not got and not held:
                got = [g["name"] for g in ruled if g["rule"]["kind"] == "others"]
            change["groups"] = sorted(set(kept) | set(got))
        if "tier" not in manual:
            # A region in several groups takes the tier of its highest-priority group (group
            # sort, then name); a tier set by hand on the region always wins (manual_fields).
            member_of = set(change.get("groups", r["groups"]))
            first = [g for g in by_priority if g["name"] in member_of and g.get("tier") is not None]
            if first:
                change["tier"] = int(first[0]["tier"])
        if "timezone" not in manual:
            member_of = set(change.get("groups", r["groups"]))
            zoned = [g for g in ruled_sorted if g["name"] in member_of and g.get("timezone")]
            if zoned:
                change["timezone"] = zoned[0]["timezone"]
        current_zone = r.get("timezone") or "UTC"
        if change and (change.get("groups", r["groups"]) != list(r["groups"])
                       or change.get("tier", r["tier"]) != r["tier"]
                       or change.get("timezone", current_zone) != current_zone):
            out[r["key"]] = {"groups": change.get("groups", list(r["groups"])),
                             "tier": change.get("tier", r["tier"]),
                             "timezone": change.get("timezone", current_zone)}
    return out


def apply_rules(connection: Any, org_id: str) -> dict[str, Any]:
    """Apply every group rule to the catalogue (manual fields untouched). Returns what changed."""
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                       {"k": f"vigil.regions:{org_id}"})
    regions = _all_regions(connection, org_id)
    groups = list_groups(connection, org_id, may_see_restricted=True)
    plan = plan_rules(regions, groups)
    for key, change in plan.items():
        connection.execute(text(
            "UPDATE vigil_regions SET groups = :g, tier = :t, timezone = :z, updated_at = now() "
            "WHERE org_id = :o AND key = :k"),
            {"o": org_id, "k": key, "g": change["groups"], "t": change["tier"],
             "z": change["timezone"]})
    return {"changed": len(plan), "regions": sorted(plan)}


# ── discovery ───────────────────────────────────────────────────────────────────────────────

#: Where a person can park regions discovery finds until they decide (the Discover sheet).
HOLDING_GROUP = "Newly discovered"


def discovered_group_name(now: Optional[float] = None) -> str:
    """The default destination: a new group named for the day, "Discovered 2026-12-16"."""
    import time as _time
    from datetime import datetime, timezone

    day = datetime.fromtimestamp(_time.time() if now is None else float(now), tz=timezone.utc)
    return f"Discovered {day:%Y-%m-%d}"


def _destination(connection: Any, org_id: str, into: Optional[Mapping[str, Any]], *,
                 see: bool = True) -> dict[str, Any]:
    """Where new regions go: ``{"group": name}`` (an existing group the person picked),
    ``{"holding": true}`` (the "Newly discovered" group), ``{"new_group": name}``, or by default
    a new group "Discovered <date>". Never a group's catch-all rule the person did not pick."""
    into = dict(into or {})
    every = {g["name"]: g for g in list_groups(connection, org_id, may_see_restricted=True)}
    # A caller who may not see restricted groups (``see``) meets one as if it did not exist: the
    # same 404 as a missing group, never its rule or its existence (#565 review).
    known = {n: g for n, g in every.items() if see or not g.get("restricted")}

    def shown(d: dict[str, Any]) -> dict[str, Any]:
        return d if see else {k: v for k, v in d.items() if k != "restricted"}

    if into.get("group"):
        name = _group_name(into["group"])
        if name not in known:
            raise RegionError("no such group", 404)
        g = known[name]
        return shown({"group": name, "create": False, "rule": (g.get("rule") or {}).get("kind"),
                      "restricted": bool(g.get("restricted"))})
    name = HOLDING_GROUP if into.get("holding") else _group_name(
        into.get("new_group") or discovered_group_name())
    if name in every and name not in known:
        # The name belongs to a group this caller cannot see: refused without saying why.
        raise RegionError("that group name cannot be used: pick another", 409)
    g = known.get(name)
    return shown({"group": name, "create": g is None,
                  "rule": ((g or {}).get("rule") or {}).get("kind"),
                  "restricted": bool((g or {}).get("restricted"))})


def discover(connection: Any, org_id: str, label_values: Callable[[], Iterable[Any]], *,
             into: Optional[Mapping[str, Any]] = None, preview: bool = False,
             see: bool = True) -> dict:
    """Upsert the regions a source reports. `label_values` is any callable returning the label's
    values: strings (`"us-east-1"`) or objects `{key, display_name?, labels?}` (the sources slice
    passes Prometheus/Grafana label_values; a test passes a list). Known keys get `last_seen_at`
    and their labels refreshed; nothing a person set is changed, and nothing is removed.

    NEW regions go where the person says (``into``, see ``_destination``; by default a new group
    "Discovered <date>"). Every specific group rule still applies to them (top traffic, a regex,
    a restricted label), but a sample group's ``others`` catch-all never takes one held in a
    group the person chose (``plan_rules``) without being asked.
    ``preview`` says what would happen (new and known keys, the destination, whether it is made)
    and writes nothing."""
    try:
        found = list(label_values())
    except Exception as error:  # noqa: BLE001 — a source's failure, in words
        raise RegionError(f"the region source could not be read: {type(error).__name__}",
                          502) from None
    if len(found) > MAX_REGIONS:
        raise RegionError(f"the source reported more than {MAX_REGIONS} regions")
    items, invalid = [], 0
    for item in found:
        body = item if isinstance(item, Mapping) else {"key": item}
        try:
            key = _key(body.get("key"))
            labels = _labels(body.get("labels"))
        except RegionError:
            invalid += 1
            continue
        items.append((key, str(body.get("display_name") or key).strip()[:200] or key, labels))
    existing = {r["key"] for r in _all_regions(connection, org_id)}
    fresh = sorted({k for k, _d, _l in items if k not in existing})
    dest = _destination(connection, org_id, into, see=see)
    if len(existing) + len(fresh) > MAX_REGIONS:
        raise RegionError(f"an org has at most {MAX_REGIONS} regions")
    if preview:
        return {"preview": True, "added": fresh, "seen": len({k for k, _d, _l in items}) - len(fresh),
                "invalid": invalid, "into": dest, "rules": {"changed": 0, "regions": []}}
    if fresh and dest["create"]:
        create_group(connection, org_id, {"name": dest["group"], "sort": 100})
    added, seen = [], []
    for key, display, labels in items:
        made = connection.execute(text(
            "INSERT INTO vigil_regions (org_id, key, display_name, labels, source, last_seen_at, "
            "groups) "
            "VALUES (:o, :k, :d, CAST(:l AS jsonb), 'discovered', now(), :g) "
            "ON CONFLICT (org_id, key) DO UPDATE SET last_seen_at = now(), "
            "labels = vigil_regions.labels || EXCLUDED.labels, "
            "display_name = CASE WHEN 'display_name' = ANY(vigil_regions.manual_fields) "
            "  OR vigil_regions.display_name <> vigil_regions.key "
            "  THEN vigil_regions.display_name ELSE EXCLUDED.display_name END "
            "RETURNING (xmax = 0) AS inserted"),
            {"o": org_id, "k": key, "d": display, "l": json.dumps(labels),
             "g": [dest["group"]]}).first()
        (added if made and made[0] else seen).append(key)
    applied = apply_rules(connection, org_id)
    return {"added": sorted(added), "seen": len(seen), "invalid": invalid,
            "into": {**dest, "create": bool(dest["create"] and added)}, "rules": applied}


# ── selector ────────────────────────────────────────────────────────────────────────────────

SELECTOR_FIELDS = ("groups", "tiers", "max_tier", "include", "exclude", "all")


def resolve_selector(connection: Any, org_id: str, selector: Mapping[str, Any], *,
                     may_see_restricted: bool) -> dict[str, Any]:
    """A task's region selector → the regions to run, in run order (tier, traffic weight desc,
    key), retired regions never included, restricted ones only for callers who may see them.

      {"all": true}                              every non-retired region
      {"groups": ["Highest traffic", "Newest regions"]}          members of any of these groups
      {"tiers": [0, 1]} or {"max_tier": 1}       by tier (with groups: narrows them)
      {"include": [...], "exclude": [...]}       explicit additions and removals (exclude wins)
    """
    if not isinstance(selector, Mapping):
        raise RegionError("a selector is an object")
    unknown = sorted(k for k in selector if k not in SELECTOR_FIELDS)
    if unknown:
        raise RegionError(f"unknown selector field(s): {', '.join(unknown)}")

    def names(field: str) -> list[str]:
        value = selector.get(field) or []
        if not isinstance(value, list) or len(value) > MAX_REGIONS:
            raise RegionError(f"{field} is a list")
        return [str(v) for v in value]

    groups = set(names("groups"))
    tiers: Optional[set[int]] = None
    if selector.get("tiers") is not None:
        tiers = {_tier(t) for t in selector["tiers"]} if isinstance(selector["tiers"], list) \
            else None
        if tiers is None:
            raise RegionError("tiers is a list of 0-3")
    if selector.get("max_tier") is not None:
        cap = _tier(selector["max_tier"])
        tiers = {t for t in (tiers if tiers is not None else {0, 1, 2, 3}) if t <= cap}
    include, exclude = set(names("include")), set(names("exclude"))
    everything = selector.get("all") is True

    pool = [r for r in list_regions(connection, org_id, may_see_restricted=may_see_restricted)
            if r["status"] != "retired"]
    picked: dict[str, dict] = {}
    for r in pool:
        hit = everything
        if groups:
            hit = hit or bool(groups & set(r["groups"]))
            if hit and tiers is not None and not everything:
                hit = r["tier"] in tiers
        elif tiers is not None:
            hit = hit or r["tier"] in tiers
        if hit or r["key"] in include:
            picked[r["key"]] = r
    for key in exclude:
        picked.pop(key, None)
    chosen = order(picked.values())
    by_group: dict[str, int] = {}
    by_tier: dict[str, int] = {}
    for r in chosen:
        for g in r["groups"]:
            by_group[g] = by_group.get(g, 0) + 1
        by_tier[str(r["tier"])] = by_tier.get(str(r["tier"]), 0) + 1
    visible_keys = {r["key"] for r in pool}
    return {"regions": [{k: r[k] for k in ("key", "display_name", "tier", "traffic_weight",
                                             "groups", "status", "timezone")} for r in chosen],
            "count": len(chosen), "by_group": by_group, "by_tier": by_tier,
            "unknown": sorted(include - visible_keys)}
