"""Score a Vigil run of the demo fleet against its injected-incident labels, with the replay
harness's rules (``vigil.replay.score``): precision and recall per incident type.

What is scored is what the report shows: every finding except those validation REJECTED (a
rejected finding sits in the report's appendix, not in its problems). The scrape-gap label is
``expect: None`` (it must stay quiet), so a finding there that was not rejected counts against
precision.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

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


def score_run(findings: Sequence[Mapping[str, Any]], verdicts: Mapping[str, Mapping[str, Any]],
              labels: Sequence[Mapping[str, Any]], series_keys: Sequence[SeriesKey] = (),
              tolerance_s: int = 1800) -> dict[str, Any]:
    """Precision/recall of the reported findings, per type and overall, plus what each label
    got (its findings and their verdicts)."""
    labs = replay_labels(labels)
    shown = [Finding.from_dict(dict(f)) for f in findings
             if verdicts.get(f["id"], {}).get("verdict") != "rejected"]
    types = {k: "clean" for k in series_keys}
    for lb in labs:
        types[lb.key] = lb.type
    res = score(shown, labs, types, tolerance_s)

    def near(lb: ReplayLabel, f: Mapping[str, Any]) -> bool:
        k = f["key"]
        return (k.get("signal"), k.get("region"), k.get("service")) == \
            (lb.key.signal, lb.key.region, lb.key.service) and \
            int(f["start"]) <= lb.end + tolerance_s and lb.start - tolerance_s <= int(f["end"])

    per_label = []
    for lab, lb in zip(labels, labs):
        got = [f for f in findings if near(lb, f)]
        per_label.append({"id": lab["id"], "type": lab["type"], "expected": lab["expected"],
                          "findings": [{"id": f["id"], "kind": f["kind"],
                                        "verdict": verdicts.get(f["id"], {}).get("verdict")}
                                       for f in got]})

    def row(t):
        return {"labels": t.labels, "recalled": t.recalled, "tp": t.tp, "fp": t.fp,
                "precision": t.precision, "recall": t.recall, "f1": t.f1}

    confirmed = score([Finding.from_dict(dict(f)) for f in findings
                       if verdicts.get(f["id"], {}).get("verdict") == "confirmed"],
                      labs, types, tolerance_s)
    return {"overall": row(res.overall), "confirmed_only": row(confirmed.overall), "per_type": {k: row(v) for k, v in res.per_type.items()},
            "labels": per_label,
            "false_positives": [{"id": f.id, "signal": f.key.signal, "region": f.key.region,
                                 "service": f.key.service, "kind": f.kind, "start": f.start,
                                 "severity": f.severity} for f in res.false_positives]}
