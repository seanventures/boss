"""The run: read every file, check every row, drop duplicates, total per account and day, write."""
from __future__ import annotations

import csv
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from .reader import read_rows, transaction_files
from .transform import Reject, Txn, normalise

CENT = Decimal("0.01")


def run(input_dir: Path, output_dir: Path) -> dict[str, Any]:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    summary = {"files": 0, "rows": 0, "accepted": 0, "duplicates": 0, "rejected": 0, "accounts": 0}
    rejects: list[tuple[str, int, str, str]] = []
    # A transaction id is unique across everything the bank sends: a row whose id this run has
    # already kept (from this file or an earlier one) is a re-delivery, kept once, first copy wins.
    kept: dict[str, Txn] = {}
    for path in transaction_files(input_dir):
        summary["files"] += 1
        for line, raw in read_rows(path):
            summary["rows"] += 1
            try:
                txn = normalise(raw)
            except Reject as exc:
                summary["rejected"] += 1
                rejects.append((path.name, line, raw.get("txn_id", ""), exc.reason))
                continue
            if txn.txn_id in kept:
                summary["duplicates"] += 1
                continue
            kept[txn.txn_id] = txn
    totals: dict[tuple[str, str], list] = defaultdict(lambda: [Decimal("0"), 0])
    for txn in kept.values():
        t = totals[(txn.account, txn.date)]
        t[0] += txn.amount
        t[1] += 1
    summary["accepted"] = len(kept)
    summary["accounts"] = len({account for account, _ in totals})
    with open(output_dir / "daily.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["account", "date", "total", "count"])
        for (account, day), (total, count) in sorted(totals.items()):
            w.writerow([account, day, str(total.quantize(CENT)), count])
    with open(output_dir / "rejects.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["file", "line", "txn_id", "reason"])
        w.writerows(rejects)
    (output_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary
