"""Grafana annotations: planned-maintenance windows and deploys (read-only).

Teams mark maintenance as Grafana annotations, so Vigil reads them:

1. **Import** records which annotation queries a dashboard uses (:func:`queries_of`): the
   built-in "Annotations & Alerts" (annotations made on that dashboard) and tag queries
   (organisation annotations carrying given tags). Queries on other datasources are recorded
   but not read.
2. **A run** reads the annotations for its period through the source (:func:`fetch`): the MCP
   server's ``get_annotations`` tool, or Grafana's ``/api/annotations``. A missing grant or
   tool is said once in coverage and the run carries on.
3. **Kinds** (:func:`classify`): an annotation whose tags or text contain a maintenance word
   (settings ``annotations.maintenance_words``) is a maintenance window; one with a deploy word
   is a deploy or release. Alert-state annotations are never read as either.
4. **Scope** (:func:`scope_of`): the regions, hosts and services the annotation names, from
   ``key:value`` tags (``region:us-west``, ``host:...``, ``service:...``) or bare tags and words
   that are a known region, host or service of the run. One that names none applies to all of
   its dashboard's scope (an organisation annotation: the whole run) for its time.
5. **Marking** (:func:`mark`): a finding inside a maintenance window on a matching series is
   context ("during planned maintenance"): explained, so it never forms a problem, never
   counts against health and never reaches the headline. "Inside" allows the query's own look-
   back after the window ends (``increase(...[1h])`` stays up for an hour) and a few minutes
   either side; a finding that starts before the window or runs on past that is reported.
   Deploys are change evidence for the validator and root cause, never suppression.

A BROAD ANNOTATION NEVER HIDES AN INCIDENT. Only Sev3 and statistical findings fold. A hard
finding (a burn-rate page, traffic to zero, a floor) or a Sev2 breach stays a problem, noted
"during planned maintenance". A window longer than ``MAX_FOLD_S`` folds nothing (listed as
context only), and so does an organisation annotation (read by a tag query) that names no
region, host or service of this run.

RESTRICTED REGIONS STAY HIDDEN. Only windows whose scope touches this run's regions, hosts or
services are used and listed (a ``region:`` tag is never taken verbatim); an unrestricted run
drops any annotation whose tags or title name a restricted region (:func:`windows`
``private``); titles pass through ``redact.line``.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Optional, Sequence

#: Slack either side of a maintenance window (5-minute buckets, clocks).
EDGE_S = 600
#: A window longer than this folds nothing (a week-long "maintenance" is not a window).
MAX_FOLD_S = 8 * 3600
#: The longest query look-back that extends a window's end (a 1-day range is not maintenance).
MAX_LAG_S = 2 * 3600
MAX_ANNOTATIONS = 500
TITLE_MAX = 200

_RANGE = re.compile(r"\[(\d+)([smhdw])\]")
_UNIT_S = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}
_KV = re.compile(r"^\s*([A-Za-z_][\w.-]*)\s*[:=]\s*(.+?)\s*$")
REGION_KEYS = ("region", "zone", "dc", "datacenter", "location")
HOST_KEYS = ("host", "instance", "node", "hostname", "server", "pod")
SERVICE_KEYS = ("service", "svc", "app", "application", "job", "component")


# --------------------------------------------------------------------------- #
# 1. Import: the dashboard's annotation queries
# --------------------------------------------------------------------------- #
def queries_of(dashboard: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The annotation queries a dashboard uses, as Vigil reads them: ``{name, kind, tags,
    match_any, enabled}`` with kind ``dashboard`` (the built-in: annotations made on this
    dashboard), ``tags`` (organisation annotations with these tags) or ``other`` (another
    datasource's query: recorded, not read)."""
    out = []
    for q in ((dashboard.get("annotations") or {}).get("list") or []):
        if not isinstance(q, Mapping):
            continue
        ds = q.get("datasource") or {}
        ds_type = str(ds.get("type") if isinstance(ds, Mapping) else ds or "")
        ds_uid = str(ds.get("uid") if isinstance(ds, Mapping) else ds or "")
        grafana = ds_type == "grafana" or ds_uid in ("-- Grafana --", "grafana") or \
            ds_type in ("", "datasource") and ds_uid in ("", "-- Grafana --")
        target = q.get("target") if isinstance(q.get("target"), Mapping) else {}
        kind = "other"
        tags: list[str] = []
        if grafana:
            if q.get("builtIn") or q.get("type") == "dashboard" or target.get("type") == "dashboard":
                kind = "dashboard"
            elif target.get("type") == "tags" or q.get("tags") or target.get("tags"):
                kind = "tags"
                tags = [str(t) for t in (target.get("tags") or q.get("tags") or []) if str(t)]
        out.append({"name": str(q.get("name") or "")[:120], "kind": kind, "tags": tags[:20],
                    "match_any": bool(target.get("matchAny", q.get("matchAny", False))),
                    "enabled": q.get("enable", True) is not False})
    return out


def default_queries() -> list[dict[str, Any]]:
    """For a signal set imported before annotation queries were recorded: its dashboard's own
    annotations (the maintenance words are matched afterwards)."""
    return [{"name": "Annotations & Alerts", "kind": "dashboard", "tags": [], "match_any": False,
             "enabled": True}]


# --------------------------------------------------------------------------- #
# 2. Run: read the annotations for the period
# --------------------------------------------------------------------------- #
def fetch(source: Any, sections: Sequence[Mapping[str, Any]], start: int, end: int,
          maintenance_words: Sequence[str] = ()) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Every annotation the run's dashboards show in [start, end], deduplicated, each with the
    dashboards it was read for (``_dashboards``; None for an organisation annotation read by a
    tag query, which applies to the whole run). Returns (annotations, note): the note says once
    why nothing could be read (no reader, no grant, a failure) and the run carries on."""
    reader = getattr(source, "fetch_annotations", None)
    if reader is None:
        return [], "annotations not read: this source cannot read Grafana annotations"
    by_id: dict[str, dict[str, Any]] = {}
    calls: list[tuple[Optional[str], tuple[str, ...], bool]] = []
    for sec in sections or ():
        uid = sec.get("dashboard_uid")
        qs = sec.get("annotations")
        qs = default_queries() if qs is None else qs
        for q in qs:
            if not q.get("enabled", True):
                continue
            if q.get("kind") == "dashboard" and uid:
                calls.append((str(uid), (), False))
            elif q.get("kind") == "tags" and q.get("tags"):
                calls.append((None, tuple(sorted(str(t) for t in q["tags"])),
                              bool(q.get("match_any"))))
        if sec.get("annotations") is None and maintenance_words:
            # an older signal set: also the organisation's maintenance-tagged annotations
            calls.append((None, tuple(sorted({str(w) for w in maintenance_words
                                              if " " not in str(w)})), True))
    seen_calls = set()
    note = None
    for uid, tags, match_any in calls:
        if (uid, tags, match_any) in seen_calls:
            continue
        seen_calls.add((uid, tags, match_any))
        try:
            rows = reader(dashboard_uid=uid, tags=list(tags) or None, match_any=match_any,
                          start=int(start), end=int(end))
        except Exception as error:  # noqa: BLE001 — annotations are context; say why, carry on
            from .redact import line

            msg = str(getattr(error, "message", "") or error) or type(error).__name__
            note = note or ("annotations not read: " + line(msg)[:300])
            continue
        for a in rows or ():
            if not isinstance(a, Mapping):
                continue
            key = str(a.get("id") or (a.get("time"), a.get("text")))
            if key not in by_id and len(by_id) >= MAX_ANNOTATIONS:
                note = note or f"annotations: only the first {MAX_ANNOTATIONS} were read"
                break
            got = by_id.setdefault(key, dict(a, _dashboards=set()))
            if uid is None:
                got["_dashboards"] = None
            elif got["_dashboards"] is not None:
                got["_dashboards"].add(uid)
    out = []
    for a in by_id.values():
        d = a.pop("_dashboards")
        a["dashboards"] = None if d is None else sorted(d)
        out.append(a)
    out.sort(key=lambda a: (_ms(a.get("time")) or 0, str(a.get("id"))))
    return out, note


def _ms(v: Any) -> Optional[int]:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# 3. Kinds and 4. scope
# --------------------------------------------------------------------------- #
def _words(a: Mapping[str, Any]) -> str:
    return " ".join([str(t) for t in a.get("tags") or []] + [str(a.get("text") or "")]).lower()


def _has(text: str, words: Iterable[str]) -> Optional[str]:
    for w in words or ():
        w = str(w).strip().lower()
        if w and re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", text):
            return w
    return None


def classify(a: Mapping[str, Any], maintenance_words: Sequence[str],
             deploy_words: Sequence[str]) -> Optional[str]:
    """``maintenance``, ``deploy`` or None. Alert-state annotations are neither."""
    if a.get("alertId") or a.get("alertName") or a.get("newState"):
        return None
    text = _words(a)
    if _has(text, maintenance_words):
        return "maintenance"
    if _has(text, deploy_words):
        return "deploy"
    return None


def scope_of(a: Mapping[str, Any], known: Mapping[str, set]) -> dict[str, list[str]]:
    """The regions, hosts and services an annotation names: ``key:value`` tags first, then any
    bare tag or word of its text that is a known region, host or service (``known``: the run's
    values by ``regions`` / ``hosts`` / ``services``). A ``key:value`` naming something this run
    does not have is counted in ``elsewhere`` (the window is about another place), never kept
    verbatim."""
    out: dict[str, set] = {"regions": set(), "hosts": set(), "services": set()}
    elsewhere = 0
    bare: list[str] = []
    for t in a.get("tags") or []:
        m = _KV.match(str(t))
        if m:
            k, v = m.group(1).lower(), m.group(2)
            dim = ("regions" if k in REGION_KEYS else "hosts" if k in HOST_KEYS else
                   "services" if k in SERVICE_KEYS else None)
            if dim:
                if v in (known.get(dim) or ()):
                    out[dim].add(v)
                else:
                    elsewhere += 1
                continue
        bare.append(str(t))
    bare += re.findall(r"[A-Za-z0-9][A-Za-z0-9_.:-]*[A-Za-z0-9]", str(a.get("text") or ""))
    for tok in bare:
        for dim in ("regions", "hosts", "services"):
            if tok in (known.get(dim) or ()):
                out[dim].add(tok)
    got: dict[str, Any] = {k: sorted(v) for k, v in out.items()}
    got["elsewhere"] = elsewhere
    return got


def names_private(a: Mapping[str, Any], private: Sequence[str]) -> bool:
    """Does the annotation's text or any tag name one of ``private`` (restricted regions'
    keys and display names), as a whole token or a tag value?"""
    hay = [str(a.get("text") or "")] + [str(t) for t in a.get("tags") or []]
    for p in private or ():
        p = str(p).strip()
        if not p:
            continue
        pat = re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(p) + r"(?![A-Za-z0-9_-])", re.I)
        if any(pat.search(h) for h in hay):
            return True
    return False


def windows(annotations: Sequence[Mapping[str, Any]], settings: Any, known: Mapping[str, set],
            private: Sequence[str] = ()) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(maintenance windows, deploys) from read annotations. A window is ``{id, title, start,
    end, regions, hosts, services, dashboards, tags, source, folds, why}`` (epoch seconds);
    ``folds`` False: listed as context, folds nothing (``why`` says so). A deploy is a
    change-feed event (``vigil.changes``: kind ``deploy``). An annotation about another place,
    or naming a restricted region (``private``), is left out entirely."""
    from .redact import line
    a_set = getattr(settings, "annotations", None)
    mw = list(getattr(a_set, "maintenance_words", None) or [])
    dw = list(getattr(a_set, "deploy_words", None) or [])
    wins, deploys = [], []
    for a in annotations:
        kind = classify(a, mw, dw)
        t0, t1 = _ms(a.get("time")), _ms(a.get("timeEnd"))
        if kind is None or t0 is None or names_private(a, private):
            continue
        start = t0 // 1000
        end = max(start, (t1 or t0) // 1000)
        title = str(a.get("text") or ", ".join(str(t) for t in a.get("tags") or []) or kind)
        title = line(re.sub(r"<[^>]+>", "", title).strip())[:TITLE_MAX]
        sc = scope_of(a, known)
        elsewhere = sc.pop("elsewhere")
        named = any(sc.values())
        if elsewhere and not named:
            continue                       # about another place: not this run's
        if kind == "maintenance":
            folds, why = True, ""
            if end - start > MAX_FOLD_S:
                folds, why = False, (f"longer than {MAX_FOLD_S // 3600} h: listed as context, "
                                     "nothing folded")
            elif a.get("dashboards") is None and not named:
                folds, why = False, ("an organisation annotation naming no region, host or "
                                     "service of this run: listed, nothing folded")
            wins.append({"id": str(a.get("id") or f"{start}"), "title": title, "start": start,
                         "end": end, **sc, "dashboards": a.get("dashboards"),
                         "tags": [str(t) for t in a.get("tags") or []
                                  if not _KV.match(str(t))][:20],
                         "source": "grafana annotation", "folds": folds, "why": why})
        else:
            ev = {"kind": "deploy", "at": start, "title": title,
                  "ref": f"annotation:{a.get('id')}", "source": "grafana annotation"}
            if end > start:
                ev["end"] = end
            if sc["services"]:
                ev["service"] = sc["services"] if len(sc["services"]) > 1 else sc["services"][0]
            if sc["regions"]:
                ev["region"] = sc["regions"] if len(sc["regions"]) > 1 else sc["regions"][0]
            deploys.append(ev)
    return wins, deploys


def as_changes(wins: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Maintenance windows as change-feed events (the validator's known-changes check)."""
    out = []
    for w in wins:
        ev = {"kind": "maintenance", "at": int(w["start"]), "end": int(w["end"]),
              "title": str(w["title"])[:160], "ref": f"annotation:{w['id']}",
              "source": "grafana annotation"}
        if w.get("regions"):
            ev["region"] = list(w["regions"])
        if w.get("services"):
            ev["service"] = list(w["services"])
        out.append(ev)
    return out


# --------------------------------------------------------------------------- #
# 5. Marking findings
# --------------------------------------------------------------------------- #
def lag_s(query: str) -> int:
    """The longest range a query looks back over (``increase(x[1h])`` -> 3600), capped."""
    best = 0
    for n, u in _RANGE.findall(query or ""):
        best = max(best, int(n) * _UNIT_S[u])
    return min(best, MAX_LAG_S)


_SVC_MATCH = re.compile(r"""\b(?:service|svc|app|job|component)\s*=~?\s*["']([A-Za-z0-9_.|-]+)["']""")


def known_values(findings: Sequence[Any], scope: Mapping[str, Any]) -> dict[str, set]:
    """This run's regions (scope), hosts (series labels) and services (series, and the
    service matchers its signals' queries pin, e.g. ``service="lb"``)."""
    regions = {str(r.get("key")) for r in scope.get("regions") or [] if r.get("key")}
    hosts: set = set()
    services: set = {v for s in scope.get("signals") or []
                     for m in _SVC_MATCH.findall(str(s.get("query") or ""))
                     for v in m.split("|") if v and not v.startswith("$")}
    for f in findings:
        if f.key.region:
            regions.add(f.key.region)
        if f.key.service:
            services.add(f.key.service)
        for k, v in f.key.labels:
            if k.lower() in HOST_KEYS:
                hosts.add(v)
            elif k.lower() in SERVICE_KEYS:
                services.add(v)
    return {"regions": regions, "hosts": hosts, "services": services}


def _on_scope(w: Mapping[str, Any], f: Any, dashboards_of: Mapping[str, set]) -> bool:
    if w.get("dashboards") is not None:
        if not set(w["dashboards"]) & dashboards_of.get(f.key.signal, set()):
            return False
    if w.get("regions") and f.key.region not in w["regions"]:
        return False
    labels = dict(f.key.labels)
    if w.get("hosts"):
        mine = {v for k, v in labels.items() if k.lower() in HOST_KEYS}
        if not mine & set(w["hosts"]):
            return False
    if w.get("services"):
        mine = {v for k, v in labels.items() if k.lower() in SERVICE_KEYS}
        if f.key.service:
            mine.add(f.key.service)
        if mine and not mine & set(w["services"]):
            return False
    return True


def mark(findings: Sequence[Any], wins: Sequence[dict[str, Any]], scope: Mapping[str, Any]
         ) -> dict[str, list[str]]:
    """Mark the findings inside a maintenance window on its scope as context (explained, with
    the note "during planned maintenance: <title>"). Returns window id -> the finding ids
    folded under it, also kept on each window as ``folded``."""
    lags = {str(s.get("id")): lag_s(str(s.get("query") or "")) for s in scope.get("signals") or []}
    dashboards_of: dict[str, set] = {}
    for sec in scope.get("signal_sets") or []:
        for sid in sec.get("signals") or []:
            if sec.get("dashboard_uid"):
                dashboards_of.setdefault(str(sid), set()).add(str(sec["dashboard_uid"]))
    out: dict[str, list[str]] = {}
    for w in wins:
        w.setdefault("folded", [])
        w.setdefault("kept", [])
    for f in findings:
        if f.explained:
            continue
        for w in wins:
            if not w.get("folds", True):
                continue
            lag = lags.get(f.key.signal, 0)
            if not (w["start"] - EDGE_S <= f.start and f.end <= w["end"] + EDGE_S + lag):
                continue
            if not _on_scope(w, f, dashboards_of):
                continue
            row = {"finding_id": f.id, "signal": f.key.signal, "region": f.key.region,
                   "labels": dict(f.key.labels), "kind": f.kind, "severity": int(f.severity),
                   "sev": f.sev}
            if never_folded(f):
                # A Sev2 line or a hard rule is an incident whatever the calendar says: it
                # stays a problem and says it happened during planned maintenance.
                what = "Sev2" if f.sev == "sev2" else "hard rule"
                f.notes = list(f.notes) + [f"during planned maintenance (kept, {what}): "
                                           f"{w['title'][:120]}"]
                w["kept"].append(row)
                break
            f.explained = True
            f.notes = list(f.notes) + [f"during planned maintenance: {w['title'][:120]}"]
            out.setdefault(w["id"], []).append(f.id)
            w["folded"].append(row)
            break
    return out


def never_folded(f: Any) -> bool:
    """A Sev2 breach or a hard finding (burn-rate page, traffic to zero, a floor: the
    structured ``Finding.hard``, which survives an episode merge) is never folded into a
    maintenance window."""
    return f.sev == "sev2" or bool(getattr(f, "hard", False))
