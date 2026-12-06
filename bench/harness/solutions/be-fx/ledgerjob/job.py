"""The run: read every file, check every row, drop duplicates, total per account and day, write."""
from __future__ import annotations

import csv
import json
from collections import defaultdict
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from .reader import read_rows, transaction_files
from .fx import NoRate, load_rates, to_eur
from .transform import Reject, normalise

CENT = Decimal("0.01")


def run(input_dir: Path, output_dir: Path) -> dict[str, Any]:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    summary = {"files": 0, "rows": 0, "accepted": 0, "duplicates": 0, "rejected": 0, "accounts": 0}
    rejects: list[tuple[str, int, str, str]] = []
    kept: dict[str, Any] = {}
    rates = load_rates(Path(input_dir) / "rates.csv")
    for path in transaction_files(input_dir):
        summary["files"] += 1
        seen: set[str] = set()
        for line, raw in read_rows(path):
            summary["rows"] += 1
            try:
                txn = normalise(raw)
                txn = replace(txn, amount=to_eur(txn.amount, txn.currency, txn.date, rates),
                              currency="EUR")
            except Reject as exc:
                summary["rejected"] += 1
                rejects.append((path.name, line, raw.get("txn_id", ""), exc.reason))
                continue
            except NoRate:
                summary["rejected"] += 1
                rejects.append((path.name, line, raw.get("txn_id", ""), "no_rate"))
                continue
            if txn.txn_id in seen:
                summary["duplicates"] += 1
                continue
            seen.add(txn.txn_id)
            kept[f"{path.name}:{line}"] = txn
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
