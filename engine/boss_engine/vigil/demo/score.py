"""Score a Vigil run of the demo fleet against its injected-incident labels, with the replay
harness's rules (``vigil.replay.score``): precision and recall per incident type, per finding and
per problem.

What is scored is what the report shows: every finding except those validation REJECTED (a
rejected finding sits in the report's appendix, not in its problems). Labels with ``expected:
reject`` (the scrape gap) must stay quiet, so a reported finding there counts against precision.

SECONDARY labels (``fleet.secondary_labels``) are what an incident also moves by construction
(the control plane's share of a dropped traffic, availability during a 5xx burst): a finding
there is a true positive, but recall is measured on the primary labels only.

Per problem: a reported problem (not every member rejected) is a true positive when one of its
reported findings matches a label; a primary label is recalled when a reported problem holds a
finding that matches it, or, for a weekly pattern shift (never an incident, reported in its own
section), when a reported pattern-shift finding does.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

from ..detect.windows import Finding
from ..replay import ReplayLabel, score
from ..series import SeriesKey


def replay_labels(labels: Sequence[Mapping[str, Any]]) -> list[ReplayLabel]:
    out = []
    for lab in labels:
        expect = None if lab.get("expected") == "reject" else lab.get("finding_kind")
        out.append(ReplayLabel(type=lab["type"], key=SeriesKey(lab["signal"], lab["region"],
                                                               lab["service"]),
                               start=int(lab["start"]), end=int(lab["end"]), expect=expect))
    return out


def _row(t) -> dict:
    return {"labels": t.labels, "recalled": t.recalled, "tp": t.tp, "fp": t.fp,
            "precision": t.precision, "recall": t.recall, "f1": t.f1}


def _matches(f: Mapping[str, Any], lab: Mapping[str, Any], tol: int) -> bool:
    k = f["key"]
    return (k.get("signal"), k.get("region"), k.get("service")) == \
        (lab["signal"], lab["region"], lab["service"]) and \
        int(f["start"]) <= int(lab["end"]) + tol and int(lab["start"]) - tol <= int(f["end"])


def score_run(findings: Sequence[Mapping[str, Any]], verdicts: Mapping[str, Mapping[str, Any]],
              labels: Sequence[Mapping[str, Any]], series_keys: Sequence[SeriesKey] = (),
              tolerance_s: int = 1800, *, secondary: Sequence[Mapping[str, Any]] = (),
              problems: Optional[Sequence[Mapping[str, Any]]] = None) -> dict[str, Any]:
    """Precision/recall of the reported findings (and problems, when given), plus what each
    label got (its findings and their verdicts)."""
    prim = replay_labels(labels)
    sec = replay_labels(secondary)
    shown = [Finding.from_dict(dict(f)) for f in findings
             if verdicts.get(f["id"], {}).get("verdict") != "rejected"]
    types = {k: "clean" for k in series_keys}
    for lb in prim + sec:
        types[lb.key] = lb.type
    res = score(shown, prim + sec, types, tolerance_s)       # precision, secondaries count as TP
    rec = score(shown, prim, types, tolerance_s)             # recall on the primaries alone
    overall = {**_row(res.overall), "labels": rec.overall.labels,
               "recalled": rec.overall.recalled, "recall": rec.overall.recall}
    p, r = overall["precision"], overall["recall"]
    overall["f1"] = (2 * p * r / (p + r)) if p and r else None
    per_type = {}
    for t, row in res.per_type.items():
        pr = rec.per_type.get(t)
        per_type[t] = {**_row(row), **({"labels": pr.labels, "recalled": pr.recalled,
                                        "recall": pr.recall} if pr is not None else {})}
    per_label = []
    for lab in labels:
        got = [f for f in findings if _matches(f, lab, tolerance_s)]
        per_label.append({"id": lab["id"], "type": lab["type"], "expected": lab["expected"],
                          "findings": [{"id": f["id"], "kind": f["kind"],
                                        "verdict": verdicts.get(f["id"], {}).get("verdict")}
                                       for f in got]})
    out = {"overall": overall, "per_type": per_type, "labels": per_label,
           "false_positives": [{"id": f.id, "signal": f.key.signal, "region": f.key.region,
                                "service": f.key.service, "kind": f.kind, "start": f.start,
                                "end": f.end, "severity": f.severity,
                                "detectors": sorted(f.detectors), "notes": f.notes[:2]}
                               for f in res.false_positives]}
    if problems is not None:
        out["problems"] = score_problems(findings, verdicts, labels, secondary, problems,
                                         tolerance_s)
    return out


def score_problems(findings: Sequence[Mapping[str, Any]],
                   verdicts: Mapping[str, Mapping[str, Any]],
                   labels: Sequence[Mapping[str, Any]], secondary: Sequence[Mapping[str, Any]],
                   problems: Sequence[Mapping[str, Any]], tolerance_s: int = 1800
                   ) -> dict[str, Any]:
    by_id = {f["id"]: f for f in findings}
    good = [lab for lab in list(labels) + list(secondary) if lab.get("expected") != "reject"]
    primary_ids = {lab["id"] for lab in labels}
    tp = fp = 0
    wrong: list[dict] = []
    recalled: set[str] = set()
    for p in problems:
        members = [by_id[i] for i in p.get("finding_ids") or [] if i in by_id
                   and verdicts.get(i, {}).get("verdict") != "rejected"]
        if not members:
            continue                       # every member rejected: in the appendix, not shown
        hits = {lab["id"] for lab in good for f in members if _matches(f, lab, tolerance_s)}
        if hits:
            tp += 1
            recalled |= hits & primary_ids
        else:
            fp += 1
            wrong.append({"id": p.get("id"), "regions": p.get("regions"),
                          "services": p.get("services"), "signals": p.get("signals"),
                          "severity": p.get("severity"), "start": p.get("start"),
                          "findings": len(members)})
    # A weekly pattern shift is never an incident: the report shows it in its own section
    # (pattern_shifts), not as a problem. Its label is recalled by a reported pattern-shift finding.
    for f in findings:
        if f.get("kind") != "pattern_shift" or verdicts.get(f["id"], {}).get("verdict") == \
                "rejected":
            continue
        recalled |= {lab["id"] for lab in labels if lab.get("finding_kind") == "pattern_shift"
                     and _matches(f, lab, tolerance_s)}
    need = [lab["id"] for lab in labels if lab.get("expected") != "reject"]
    got = [i for i in need if i in recalled]
    return {"reported": tp + fp, "tp": tp, "fp": fp,
            "precision": tp / (tp + fp) if tp + fp else None,
            "labels": len(need), "recalled": len(got),
            "recall": len(got) / len(need) if need else None,
            "missed": [i for i in need if i not in recalled], "false_problems": wrong}
