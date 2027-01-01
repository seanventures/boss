"""JSON, CSV and a printable HTML page for a report. Cells are formula-safe, HTML is escaped."""
from __future__ import annotations

import csv
import html
import io
import json
from typing import Any

CSV_COLUMNS = ("obligation_id", "obligation_title", "status", "control_id", "control_owner",
               "evidence_refs", "attestation_id", "attestation_period", "attestation_outcome",
               "attester", "attested_at", "open_exception")
_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def to_json(report: dict[str, Any]) -> str:
    return json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def _cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_FORMULA_STARTS) else text


def flat_rows(report: dict[str, Any]) -> list[list[str]]:
    out: list[list[str]] = []
    for row in report["rows"]:
        ob = row["obligation"]
        controls = row["controls"] or [None]
        for c in controls:
            a = (c or {}).get("attestation") or {}
            out.append([ob["id"], ob["title"], row["status"], (c or {}).get("id", ""),
                        (c or {}).get("owner", ""),
                        ";".join(e["ref"] for e in (c or {}).get("evidence", [])),
                        a.get("id", ""), a.get("period", ""), a.get("outcome", ""),
                        a.get("attester", ""), a.get("attested_at", ""),
                        "yes" if (c or {}).get("open_exception") else "no"])
    return out


def to_csv(report: dict[str, Any]) -> str:
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(CSV_COLUMNS)
    for r in flat_rows(report):
        w.writerow([_cell(v) for v in r])
    return out.getvalue()


def to_html(report: dict[str, Any]) -> str:
    e = html.escape
    head = "".join(f"<th>{e(c.replace('_', ' '))}</th>" for c in CSV_COLUMNS)
    body = "".join("<tr>" + "".join(f"<td>{e(v)}</td>" for v in r) + "</tr>"
                   for r in flat_rows(report))
    summ = ", ".join(f"{e(k)}: {v}" for k, v in report["summary"].items())
    return ("<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<title>Regulatory traceability report</title><style>"
            "body{font:13px sans-serif;margin:1.5em}table{border-collapse:collapse;width:100%}"
            "th,td{border:1px solid #888;padding:3px 6px;text-align:left;vertical-align:top}"
            "@media print{body{margin:0}tr{page-break-inside:avoid}}</style></head><body>"
            f"<h1>Obligation to attestation traceability</h1><p>Generated {e(report['generated_at'])}"
            f"; period {e(str(report['period'] or 'all'))}. {summ}</p>"
            f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></body></html>\n")
