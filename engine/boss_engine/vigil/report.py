"""The Health & anomaly report as JSON: schema ``anomaly_report.v1`` (DESIGN §8).

``build`` is a pure function from what the pipeline wrote to the run folder (scope, coverage,
health, problems, findings with their validation verdicts, sparkline windows) to one JSON
document. The renderers (``vigil.render``) turn that document into HTML, Confluence storage
format and Markdown; nothing in a rendering is computed anywhere else, so every format says the
same thing.

Sections, in DESIGN §8 order:

1. ``fleet``: grade, score, availability (traffic-weighted) against last week and the 4-week
   average, the regions not collected;
2. ``groups``: each region group with its grade, worst region, and control/data-plane
   availability;
3. ``heatmap``: regions x days, the grade of each day;
4. ``problems.new``: ranked by severity, then region tier, then customer impact; each card has
   its regions, a sparkline (series, normal band, window), the verdict, tickets and root cause;
5. ``problems.ongoing`` / ``recurring`` / ``resolved``;
6. ``pattern_shifts``: findings, not incidents;
7. ``customer_impact``; 8. ``changes``; 9. ``alert_hygiene``; 10. ``actions``;
11. ``appendix``: method, health-model version, rejected and inconclusive anomalies, coverage
    per region, cost, and "this report's data is kept until <date>".
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional, Sequence

SCHEMA = "anomaly_report.v1"
VERDICTS = ("confirmed", "inconclusive", "rejected", "unvalidated")
_DIRECTION_WORDS = {"up": "up", "down": "down"}
_KIND_WORDS = {"leak": "rising steadily", "saturation": "near its limit",
               "peer_outlier": "out of line with its peers", "pattern_shift": "weekly pattern moved"}


class ReportError(ValueError):
    pass


def iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _num(x: Any) -> Optional[float]:
    if x is None or isinstance(x, bool):
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return round(f, 6) if math.isfinite(f) else None


def problem_verdict(verdicts: Iterable[str]) -> str:
    """A problem is confirmed when any member is; rejected only when every member is."""
    vs = [v for v in verdicts if v]
    if not vs:
        return "unvalidated"
    if "confirmed" in vs:
        return "confirmed"
    if all(v == "rejected" for v in vs):
        return "rejected"
    if "inconclusive" in vs:
        return "inconclusive"
    return "unvalidated"


def problem_title(p: Mapping[str, Any], findings: Mapping[str, Mapping[str, Any]]) -> str:
    members = [findings[i] for i in p.get("finding_ids") or [] if i in findings]
    services = p.get("services") or []
    signals = p.get("signals") or []
    regions = p.get("regions") or []
    what = ", ".join(services[:3]) or ", ".join(signals[:2]) or "a signal"
    kinds = {m.get("kind") for m in members}
    dirs = {m.get("direction") for m in members}
    if len(kinds) == 1 and next(iter(kinds)) in _KIND_WORDS:
        how = _KIND_WORDS[next(iter(kinds))]
    elif len(dirs) == 1:
        how = f"{', '.join(signals[:2])} {_DIRECTION_WORDS.get(next(iter(dirs)), '')}".strip()
    else:
        how = ", ".join(signals[:3])
    where = (f"in {len(regions)} regions" if len(regions) > 1
             else f"in {regions[0]}" if regions else "")
    return " ".join(x for x in (what + ":", how, where) if x).strip()


_COMPONENT_WORDS = {"availability": "availability", "latency": "latency", "errors": "errors",
                    "saturation": "saturation", "anomaly": "anomaly load"}


def rollup_why(r: Mapping[str, Any]) -> list[str]:
    """Why a group or the fleet has its grade: the roll-up's own reasons, else its worst member."""
    why = [str(w) for w in r.get("why") or [] if w]
    if not why:
        score = _num(r.get("score"))
        if r.get("grade") == "Unknown" or score is None:
            why = ["not enough data to grade"]
        else:
            why = [f"score {score:.0f}: traffic-weighted over its members"
                   + (f"; worst member {r['worst']}" if r.get("worst") else "")]
    return why


def grade_why(r: Mapping[str, Any], units: Sequence[Mapping[str, Any]]) -> list[str]:
    """Why a region has its grade, always said: the roll-up's reasons, then the services that
    pulled it down and which components did (each component scores 0-100: 100 with none of its
    budget used, 75 with exactly the budget used, 0 at twice the budget)."""
    why = [str(w) for w in r.get("why") or [] if w]
    worst = sorted((u for u in units if u.get("score") is not None),
                   key=lambda u: float(u["score"]))[:2]
    for u in worst:
        if float(u["score"]) >= 90 and why:
            continue
        low = sorted(((k, v) for k, v in (u.get("components") or {}).items()
                      if v is not None and float(v) < 75), key=lambda kv: float(kv[1]))
        parts = [f"{_COMPONENT_WORDS.get(k, k)} {float(v):.0f}/100" for k, v in low]
        av = _num(u.get("availability"))
        if av is not None:
            parts.insert(0, f"availability {av * 100:.2f}%"
                         + (" missed its objective (score capped)" if u.get("availability_missed")
                            else ""))
        line = f"{u.get('service') or 'unit'}: score {float(u['score']):.0f}"
        if parts:
            line += " (" + "; ".join(parts) + ")"
        why.append(line)
        why += [str(w) for w in (u.get("why") or [])[:2] if w]
    if not why:
        score = _num(r.get("score"))
        why = ["not enough data to grade"] if score is None else \
            [f"score {score:.0f}: every service within its objectives"]
    return list(dict.fromkeys(why))


#: A check's result in words, and as pass/fail for a reader (skipped is neither).
CHECK_OK = {"agree": True, "disagree": False, "skipped": None}


def problem_validation(findings: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One row per deterministic check for a whole problem (not one per finding): its result
    over the problem's findings (agree when every finding that ran it agreed, disagree when any
    disagreed, skipped when none ran it), how many findings gave each result, and one detail
    (a disagreeing finding's first, else an agreeing one's)."""
    rows: dict[str, dict[str, Any]] = {}
    for f in findings:
        for c in f.get("checks") or []:
            name = str(c.get("check") or c.get("name") or "check")
            row = rows.setdefault(name, {"check": name, "agree": 0, "disagree": 0, "skipped": 0,
                                         "detail": "", "regions": []})
            res = str(c.get("result") or "skipped")
            res = res if res in CHECK_OK else "skipped"
            row[res] += 1
            if res == "disagree" and f.get("region") and f["region"] not in row["regions"]:
                row["regions"].append(f["region"])
            detail = str(c.get("detail") or "")
            if detail and (res == "disagree" and not row.get("_d") or not row["detail"]):
                row["detail"] = detail
                row["_d"] = res == "disagree"
    out = []
    for row in rows.values():
        row.pop("_d", None)
        row["result"] = "disagree" if row["disagree"] else "agree" if row["agree"] else "skipped"
        row["ok"] = CHECK_OK[row["result"]]
        out.append(row)
    order_ = {"requery": 0, "changepoint": 1, "coverage": 2, "alternate_source": 3,
              "baseline": 4, "peers": 5, "changes": 6, "exclusions": 7}
    return sorted(out, key=lambda r: (order_.get(r["check"], 99), r["check"]))


def signal_set_sections(scope: Mapping[str, Any], findings: Sequence[Mapping[str, Any]],
                        cards: Mapping[str, Sequence[Mapping[str, Any]]],
                        breaches: Mapping[str, Any]) -> list[dict[str, Any]]:
    """A task over several dashboards: the report by dashboard (signal set). Each section names
    its signals, its findings and the regions they are in, the problems that involve its
    signals (worst first) and its Sev2/Sev3 breaches. One section per set, in the task's order;
    none for a single-dashboard task (the whole report is that dashboard)."""
    sets = list(scope.get("signal_sets") or [])
    if len(sets) < 2:
        return []
    out = []
    for s in sets:
        mine = set(s.get("signals") or [])
        fs = [f for f in findings if (f.get("key") or {}).get("signal") in mine]
        probs = [c for k in ("new", "ongoing", "recurring") for c in cards.get(k) or []
                 if any(r.get("signal") in mine for r in c.get("findings") or [])]
        probs.sort(key=lambda c: (-int(c.get("severity") or 0), str(c.get("id"))))
        br = [b for b in (breaches.get("breaches") or []) if b.get("signal") in mine]
        regions = sorted({str((f.get("key") or {}).get("region")) for f in fs
                          if (f.get("key") or {}).get("region")})
        out.append({"id": s.get("id"), "name": s.get("name"), "signals": sorted(mine),
                    "findings": len(fs), "regions": regions,
                    "problems": [{"id": c["id"], "title": c.get("title"),
                                  "severity": c.get("severity"), "status": c.get("status")}
                                 for c in probs],
                    "breaches": {"sev2": sum(1 for b in br if b.get("sev") == 2),
                                 "sev3": sum(1 for b in br if b.get("sev") == 3)}})
    return out


def threshold_sev(f: Mapping[str, Any]) -> Optional[int]:
    """A threshold finding's severity band (2 or 3): ``sev`` on the finding, or in its
    ``threshold`` details (the S2 threshold detector's shape)."""
    for v in (f.get("sev"), (f.get("threshold") or {}).get("sev")):
        if isinstance(v, (int, float)) and not isinstance(v, bool) and int(v) in (2, 3):
            return int(v)
        if isinstance(v, str) and v.strip().lower().lstrip("sev") in ("2", "3"):
            return int(v.strip().lower().lstrip("sev"))
    return None


def threshold_breaches(findings: Sequence[Mapping[str, Any]],
                       verdicts: Mapping[str, Mapping[str, Any]],
                       tiers: Mapping[str, int],
                       units: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """The Sev2 and Sev3 breaches: every ``kind=threshold`` finding (S2's hard-rule detector:
    the signal crossed a Grafana threshold line and stayed over it), as service, region, start,
    duration, peak and the line it crossed. Sev2 first, then by region priority and start. A
    rejected breach (the re-query found no crossing) is left out, as it is everywhere else.
    ``spikes``: extreme excursions shorter than the persistence rule (shown, never incidents). The unit
    is the signal's own (``units``) when the finding has none, so 0.082 reads as 8.2%."""
    rows, spikes = [], []
    units = units or {}
    for f in findings:
        if f.get("kind") not in ("threshold", "spike"):
            continue
        if verdicts.get(f.get("id"), {}).get("verdict") == "rejected":
            continue
        th = dict(f.get("threshold") or {})
        sev = threshold_sev(f)
        key = f.get("key") or {}
        start, end = f.get("start"), f.get("end")
        dur = f.get("duration_s", th.get("duration_s"))
        if dur is None and start is not None and end is not None:
            dur = int(end) - int(start)
        line = f.get("line", th.get("line"))
        peak = f.get("peak", th.get("peak", f.get("observed")))
        rows.append({
            "id": f.get("id"), "sev": sev, "service": key.get("service"),
            "region": key.get("region"), "signal": key.get("signal"),
            "start": iso(start) if start is not None else None,
            "start_ts": int(start) if start is not None else None,
            "duration_s": int(dur) if isinstance(dur, (int, float)) else None,
            "peak": _num(peak if isinstance(peak, (int, float)) else None),
            "peak_at": iso(f.get("peak_ts")) if f.get("peak_ts") is not None else None,
            "line": _num(line if isinstance(line, (int, float)) else None),
            "direction": f.get("direction", th.get("direction")),
            "unit": f.get("unit", th.get("unit")) or units.get(str(key.get("signal"))),
            "verdict": verdicts.get(f.get("id"), {}).get("verdict", "unvalidated")})
        if f.get("kind") == "spike":
            spikes.append({**rows.pop(), "spike": True})
    rows.sort(key=lambda r: (r["sev"] or 9, tiers.get(r["region"] or "", 3), r["start_ts"] or 0,
                             str(r["id"])))
    return {"breaches": rows, "spikes": spikes,
            "counts": {"sev2": sum(1 for r in rows if r["sev"] == 2),
                       "sev3": sum(1 for r in rows if r["sev"] == 3), "spikes": len(spikes)}}


#: What a failed query shows in a report, which can be published: its class and its receipt,
#: never the error's own words (those stay in the run log, redacted).
FAILED_QUERY_FIELDS = ("signal", "region", "reason", "receipt", "attempts")


def _published_coverage(c: Mapping[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in c.items() if k != "seconds"}
    if "signals_failed" in out:
        out["signals_failed"] = [{k: q[k] for k in FAILED_QUERY_FIELDS if k in q}
                                 for q in out.get("signals_failed") or [] if isinstance(q, Mapping)]
    return out


def _finding_row(f: Mapping[str, Any], verdict: Mapping[str, Any]) -> dict[str, Any]:
    key = f.get("key") or {}
    return {"id": f["id"], "kind": f["kind"], "direction": f["direction"],
            "signal": key.get("signal"), "region": key.get("region"),
            "service": key.get("service"), "start": iso(f["start"]), "end": iso(f["end"]),
            "start_ts": int(f["start"]), "end_ts": int(f["end"]), "peak": iso(f.get("peak_ts")),
            "observed": _num(f.get("observed")), "expected": _num(f.get("expected")),
            "magnitude_rel": _num(f.get("magnitude_rel")), "z": _num(f.get("z")),
            "severity": int(f.get("severity") or 0), "detectors": sorted(f.get("detectors") or {}),
            "verdict": verdict.get("verdict", "unvalidated"),
            "checks": [{**c, "ok": CHECK_OK.get(str(c.get("result")))}
                       for c in verdict.get("checks", [])],
            "notes": list(f.get("notes") or []),
            # S5: the validator agent's word on a disagreement, and the window it settled on.
            "adjudicated_by": verdict.get("adjudicated_by"), "verdict_note": verdict.get("note")
            or "",
            # "not agent-checked" when the run's validation budget ran out first (v1.5.3).
            "label": verdict.get("label") or "", "adjusted": ({"start": iso(verdict["bounds"]["start"]),
                                 "end": iso(verdict["bounds"]["end"])}
                                if verdict.get("bounds") else None),
            # S2: judged against a baseline still being learned (less history than asked).
            "learning_baseline": bool(f.get("learning_baseline"))}


def build(*, task: Mapping[str, Any], period: tuple[int, int], version: int,
          generated_at: int, expires_at: str, scope: Mapping[str, Any],
          coverage: Sequence[Mapping[str, Any]], health: Mapping[str, Any],
          heatmap: Mapping[str, Any], availability_history: Mapping[str, Any],
          problems: Sequence[Mapping[str, Any]], resolved: Sequence[Mapping[str, Any]],
          findings: Sequence[Mapping[str, Any]], verdicts: Mapping[str, Mapping[str, Any]],
          sparklines: Mapping[str, Mapping[str, Any]],
          impact: Optional[Mapping[str, Any]] = None, root_causes: Optional[Mapping] = None,
          dry_run: bool = False, run: Optional[Mapping[str, Any]] = None,
          cost: Optional[Mapping[str, Any]] = None, summary: str = "",
          maintenance: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """The report document (see module doc). Pure: same inputs, same output."""
    tiers = {r["key"]: int(r.get("tier", 2)) for r in scope.get("regions") or []}
    group_tiers = dict(scope.get("group_tiers") or {})
    groups_of = {r["key"]: list(r.get("groups") or []) for r in scope.get("regions") or []}
    by_id = {f["id"]: f for f in findings}
    impact = impact or {}
    root_causes = root_causes or {}
    tickets_by_problem = {k: list(v) for k, v in (impact.get("by_problem") or {}).items()}

    not_collected = [{"region": c["region"], "reason": c.get("reason") or "not collected"}
                     for c in coverage if c.get("status") != "collected"]
    fleet = dict(health.get("fleet") or {})
    hist = availability_history or {}
    fleet_out = {
        "grade": fleet.get("grade", "Unknown"), "score": _num(fleet.get("score")),
        "availability": _num(fleet.get("availability")),
        "availability_last_week": _num(hist.get("last_week")),
        "availability_4w_avg": _num(hist.get("avg_4w")),
        "why": rollup_why(fleet),
        "regions_total": len(scope.get("regions") or []),
        "regions_collected": sum(1 for c in coverage if c.get("status") == "collected"),
        "not_collected": not_collected, "partial": bool(fleet.get("partial") or not_collected or
                                                     any(c.get("signals_failed") for c in coverage)),
    }

    units = health.get("units") or []
    plane_avail: dict[tuple[str, str], list[tuple[float, float]]] = {}
    for u in units:
        # A unit's plane comes from its own availability source; the data/control split per
        # region is shown when units carry it (health skills that name planes).
        plane = (u.get("plane") or "data")
        if u.get("availability") is not None:
            plane_avail.setdefault((u.get("region") or "", plane), []).append(
                (float(u["availability"]), float(u.get("traffic") or 0.0)))

    def avail(regions: Iterable[str], plane: str) -> Optional[float]:
        pairs = [p for r in regions for p in plane_avail.get((r, plane), [])]
        w = sum(b for _a, b in pairs)
        if not pairs:
            return None
        if w <= 0:
            return _num(sum(a for a, _b in pairs) / len(pairs))
        return _num(sum(a * b for a, b in pairs) / w)

    group_rows = []
    for g in health.get("groups") or []:
        members = list(g.get("members") or [])
        group_rows.append({
            "name": g["name"], "grade": g.get("grade", "Unknown"), "score": _num(g.get("score")),
            "availability": _num(g.get("availability")), "worst_region": g.get("worst"),
            "availability_data": avail(members, "data"),
            "availability_control": avail(members, "control"),
            "regions": members, "why": rollup_why(g), "partial": bool(g.get("partial")),
            # The group's own tier as saved; a group with none takes its best member's.
            "tier": int(group_tiers[g["name"]]) if group_tiers.get(g["name"]) is not None
            else min((tiers.get(m, 3) for m in members), default=3)})
    group_rows.sort(key=lambda g: (g["tier"], g["name"]))

    units_by_region: dict[str, list[Mapping[str, Any]]] = {}
    for u in health.get("units") or []:
        units_by_region.setdefault(u.get("region") or "", []).append(u)
    region_rows = []
    for r in health.get("regions") or []:
        region_rows.append({"region": r["name"], "grade": r.get("grade", "Unknown"),
                            "score": _num(r.get("score")),
                            "availability": _num(r.get("availability")),
                            "tier": tiers.get(r["name"], 2), "groups": groups_of.get(r["name"], []),
                            "why": grade_why(r, units_by_region.get(r["name"], []))})
    for c in not_collected:
        if not any(x["region"] == c["region"] for x in region_rows):
            region_rows.append({"region": c["region"], "grade": "Unknown", "score": None,
                                "availability": None, "tier": tiers.get(c["region"], 2),
                                "groups": groups_of.get(c["region"], []),
                                "why": [f"not collected: {c['reason']}"]})
    region_rows.sort(key=lambda r: (r["tier"], r["region"]))

    cards: dict[str, list[dict[str, Any]]] = {"new": [], "ongoing": [], "recurring": []}
    rejected_problems = []
    for p in problems:
        member_verdicts = [verdicts.get(i, {}).get("verdict", "unvalidated")
                           for i in p.get("finding_ids") or []]
        verdict = problem_verdict(member_verdicts)
        origin = p.get("origin")
        spark = sparklines.get(origin) if origin else None
        if spark is None:
            spark = next((sparklines[i] for i in p.get("finding_ids") or [] if i in sparklines),
                         None)
        tickets = tickets_by_problem.get(p["id"], [])
        card = {
            "id": p["id"], "title": problem_title(p, by_id), "severity": int(p["severity"]),
            "sev": p.get("sev"), "sev_why": p.get("sev_why", ""),
            "below_line": bool(p.get("below_line")),
            "status": p.get("status", "new"), "previous_id": p.get("previous_id"),
            "regions": list(p.get("regions") or []), "services": list(p.get("services") or []),
            "signals": list(p.get("signals") or []), "start": iso(p["start"]),
            "end": iso(p["end"]), "region_tier": min((tiers.get(r, 3) for r in
                                                      p.get("regions") or []), default=3),
            "origin": {"finding_id": origin, "reason": p.get("origin_reason", "")},
            "verdict": verdict, "member_verdicts": dict(zip(p.get("finding_ids") or [],
                                                            member_verdicts)),
            "findings": [_finding_row(by_id[i], verdicts.get(i, {}))
                         for i in p.get("finding_ids") or [] if i in by_id],
            "sparkline": spark, "tickets": tickets,
            "root_cause": root_causes.get(p["id"]),
        }
        card["validation"] = problem_validation(card["findings"])
        # Kept as a problem though it happened inside a maintenance window (a Sev2 line or a
        # hard rule is never folded): the card says so.
        card["during_maintenance"] = sorted({
            str(n).split(": ", 1)[-1] for f in card["findings"] for n in f.get("notes") or []
            if str(n).startswith("during planned maintenance (kept")})
        if verdict == "rejected":
            rejected_problems.append(card)
            continue
        cards.setdefault(card["status"], []).append(card)
    for k in cards:
        cards[k].sort(key=lambda c: (-c["severity"], c["region_tier"], -len(c["tickets"]),
                                     c["start"] or "", c["id"]))

    shifts = [_finding_row(f, verdicts.get(f["id"], {})) for f in findings
              if f["kind"] == "pattern_shift"]
    shifts.sort(key=lambda f: (tiers.get(f["region"] or "", 3), f["start_ts"], f["id"]))
    rejected = [_finding_row(f, verdicts[f["id"]]) for f in findings
                if verdicts.get(f["id"], {}).get("verdict") == "rejected"]
    inconclusive = [_finding_row(f, verdicts[f["id"]]) for f in findings
                    if verdicts.get(f["id"], {}).get("verdict") == "inconclusive"]
    # CONTEXT, NOT INCIDENTS (v1.5.3): chronic burns and the other kinds the detector classes
    # as not incidents, settled without the agent and never problems.
    context = [_finding_row(f, verdicts[f["id"]]) for f in findings
               if verdicts.get(f["id"], {}).get("verdict") == "context"]

    actions = []
    for c in cards["new"] + cards["ongoing"] + cards["recurring"]:
        if c["verdict"] in ("confirmed", "inconclusive") and c["severity"] >= 60:
            actions.append({"problem_id": c["id"],
                            "action": ("Investigate the root cause"
                                       if c["root_cause"] is None or (c["root_cause"] or {}).get(
                                           "status") == "not_investigated"
                                       else "Review the proposed root cause"),
                            "why": c["title"], "severity": c["severity"]})

    models = health.get("models") or [health.get("model") or {}]
    # WHAT ROOT CAUSE READS (acceptance D-11): each health model the scores used, with the
    # services it covers and its investigation context (repos, logs, hosts by reference,
    # runbooks, owners) from the task's skills, so the problem screen shows where root cause
    # looks. References only: a skill never holds a credential.
    skills_by_name = {str(sk.get("name")): sk for sk in
                      (scope.get("health_model") or {}).get("skills") or []
                      if isinstance(sk, Mapping)}
    models = [{**m, **{k: skills_by_name[str(m.get("name"))].get(k)
                       for k in ("services", "investigate", "skill_key")
                       if skills_by_name[str(m.get("name"))].get(k) is not None}}
              if str(m.get("name")) in skills_by_name else dict(m) for m in models]
    method = {
        "pipeline": "scope, per-region collect/profile/detect, peers, grouping, health, "
                    "validation, impact, render",
        "detectors": "same-time-of-week baseline, MSTL, CUSUM, PELT change points, count, "
                     "latency, error, saturation, leak and weekly-pattern detectors; "
                     "Benjamini-Hochberg false-discovery control; peer comparison per group",
        "baseline_weeks": scope.get("baseline_weeks"), "step_s": scope.get("step_s"),
        "settings_version": scope.get("settings_version"),
        "signals": len(scope.get("signals") or []),
    }
    incidents = list(impact.get("incidents") or [])
    if not fleet_out["regions_collected"] and fleet_out["regions_total"]:
        summary = "No regional telemetry was collected. Health, anomaly trends and dashboard-linked customer impact could not be assessed."
    if incidents:
        summary = " ".join(filter(None, (summary, f"{len(incidents)} incident filings are in scope, including overlaps.")))
    doc = {
        "schema": SCHEMA, "version": int(version), "dry_run": bool(dry_run),
        "task": {"id": task.get("id"), "name": task.get("name"), "version": task.get("version")},
        "period": {"start": iso(period[0]), "end": iso(period[1]), "start_ts": int(period[0]),
                   "end_ts": int(period[1]),
                   # A rerun moved onto the step grid says so (what was asked, what ran).
                   **({"note": str(((scope.get("period") or {}).get("note")))}
                      if isinstance(scope.get("period"), Mapping)
                      and (scope.get("period") or {}).get("note") else {})},
        "generated_at": iso(generated_at), "available_until": expires_at,
        "run": dict(run or {}), "summary": summary,
        "fleet": fleet_out,
        # Right after the KPI block: the Sev2/Sev3 lines a signal crossed (DESIGN §6).
        "threshold_breaches": threshold_breaches(
            findings, verdicts, tiers, {str(x.get("id")): x.get("unit")
                                        for x in scope.get("signals") or []
                                        if isinstance(x, Mapping)}),
        "groups": group_rows, "regions": region_rows,
        "heatmap": dict(heatmap),
        "notices": [dict(n) for c in coverage for n in c.get("notices") or []],
        "problems": {**cards, "resolved": [dict(r) for r in resolved],
                     "counts": {k: len(v) for k, v in cards.items()}},
        "incidents": incidents,
        "ticket_coverage": {"severity_search_complete": bool(impact.get("severity_search_complete")),
                            "seen": impact.get("seen", 0), "notes": list(impact.get("notes") or [])},
        "observed_events": [dict(row) for c in coverage for row in c.get("observed_events") or []],
        "weekly_trends": [dict(row) for c in coverage for row in c.get("weekly_trends") or []],
        "pattern_shifts": shifts,
        "ticket_correlations": list(impact.get("tickets") or []),
        "customer_impact": [],
        # S5: hours with an unusual number of tickets that no problem explains.
        "customer_impact_spikes": list(impact.get("unmatched_spikes") or []),
        "changes": list(scope.get("changes") or []),
        # Grafana maintenance annotations and what each folded as context (never a problem).
        "planned_maintenance": planned_maintenance(maintenance or {}),
        "maintenance_headline": "",
        "alert_hygiene": list(scope.get("alert_hygiene") or []),
        "actions": actions,
        "appendix": {
            "method": method, "health_models": models,
            "rejected": rejected, "rejected_problems": rejected_problems,
            "inconclusive": inconclusive,
            "context": context,
            # Timings stay in coverage/<region>.json: the report is the same for the same data.
            "coverage": [_published_coverage(c) for c in coverage],
            # Said once: why annotations (maintenance, deploys) could not be read, if so.
            "annotations": str((maintenance or {}).get("note") or ""),
            "cost": dict(cost or {"tokens": 0, "usd": 0.0}),
            "retention": f"This report's data is kept until {expires_at[:10]}.",
        },
    }
    doc["maintenance_headline"] = maintenance_headline(doc["planned_maintenance"],
                                                       doc["problems"])
    from . import report_links
    doc["upstream_review"] = impact.get("upstream_review", {})
    report_links.attach(doc, scope)
    from .customer_evidence import correlations
    doc["customer_impact"] = correlations(doc)
    from .ticket_validation import reconcile
    doc["ticket_validation"] = reconcile(doc, impact.get("unresolved_scope", []))
    # Several dashboards: the report by dashboard too (sections), after the whole-fleet view.
    doc["signal_set_sections"] = signal_set_sections(scope, findings, cards,
                                                     doc.get("threshold_breaches") or {})
    check(doc)
    return doc


def planned_maintenance(doc: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The maintenance windows found, each with its scope, what was folded under it as
    context, and what was kept as a problem though it happened inside (Sev2, hard rules)."""
    out = []
    for w in doc.get("windows") or []:
        scope = [*(w.get("regions") or []), *(w.get("hosts") or []), *(w.get("services") or [])]
        folded = list(w.get("folded") or [])
        kept = list(w.get("kept") or [])
        out.append({"title": str(w.get("title") or "planned maintenance"),
                    "start": iso(int(w["start"])), "end": iso(int(w["end"])),
                    "scope": scope or ["everything on its dashboards"],
                    "source": str(w.get("source") or "grafana annotation"),
                    "folds": bool(w.get("folds", True)), "why": str(w.get("why") or ""),
                    "folded": len(folded),
                    "folded_sev2": sum(1 for x in folded if x.get("sev") == "sev2"),
                    "folded_signals": sorted({str(x.get("signal")) for x in folded})[:20],
                    "findings": [str(x.get("finding_id")) for x in folded][:200],
                    "kept": len(kept), "kept_findings": [str(x.get("finding_id"))
                                                         for x in kept][:200]})
    return out


def maintenance_headline(rows: Sequence[Mapping[str, Any]],
                         cards: Mapping[str, Sequence[Mapping[str, Any]]]) -> str:
    """One line for the summary: what maintenance windows folded, and which problems happened
    during one anyway (never hidden)."""
    folded = sum(int(r.get("folded") or 0) for r in rows)
    folded_sev2 = sum(int(r.get("folded_sev2") or 0) for r in rows)
    during = [c for k in ("new", "ongoing", "recurring") for c in cards.get(k) or []
              if c.get("during_maintenance")]
    bits = []
    if folded:
        bits.append(f"{folded} finding{'s' if folded != 1 else ''} "
                    f"({folded_sev2} at Sev2) kept as context under maintenance windows")
    if during:
        sev2 = sum(1 for c in during if c.get("sev") == "sev2")
        bits.append(f"{len(during)} problem{'s' if len(during) != 1 else ''} "
                    f"({sev2} Sev2) occurred during planned maintenance")
    return "; ".join(bits)


_REQUIRED = ("schema", "version", "task", "period", "fleet", "groups", "heatmap", "problems",
             "pattern_shifts", "customer_impact", "changes", "alert_hygiene", "actions",
             "appendix")


def check(doc: Mapping[str, Any]) -> None:
    """The shape every renderer relies on."""
    missing = [k for k in _REQUIRED if k not in doc]
    if missing:
        raise ReportError(f"report is missing {', '.join(missing)}")
    if doc["schema"] != SCHEMA:
        raise ReportError(f"report schema is {doc['schema']!r}, not {SCHEMA}")
    for k in ("new", "ongoing", "recurring", "resolved"):
        if not isinstance(doc["problems"].get(k), list):
            raise ReportError(f"problems.{k} must be a list")
    if "retention" not in doc["appendix"]:
        raise ReportError("the appendix must say how long the data is kept")


def counts(doc: Mapping[str, Any]) -> dict[str, int]:
    """Numbers for the run index (never text)."""
    p = doc["problems"]
    return {"problems_new": len(p["new"]), "problems_ongoing": len(p["ongoing"]),
            "problems_recurring": len(p["recurring"]), "problems_resolved": len(p["resolved"]),
            "pattern_shifts": len(doc["pattern_shifts"]),
            "rejected": len(doc["appendix"]["rejected"]),
            "inconclusive": len(doc["appendix"]["inconclusive"]),
            "context_findings": len(doc["appendix"].get("context") or []),
            "not_agent_checked": sum(1 for r in doc["appendix"]["inconclusive"]
                                     if r.get("label") == "not agent-checked"),
            "regions_not_collected": len(doc["fleet"]["not_collected"]),
            "threshold_breaches": len((doc.get("threshold_breaches") or {}).get("breaches")
                                      or []),
            "report_version": int(doc["version"])}
