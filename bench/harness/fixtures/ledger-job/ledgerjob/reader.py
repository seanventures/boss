"""The bank's files: `tx-*.csv` in the input folder, read in name order."""
from __future__ import annotations

import csv
from pathlib import Path
from typing import Iterator

COLUMNS = ("txn_id", "account", "date", "amount", "currency")


def transaction_files(folder: Path) -> list[Path]:
    return sorted(p for p in Path(folder).glob("tx-*.csv") if p.is_file())


def read_rows(path: Path) -> Iterator[tuple[int, dict[str, str]]]:
    """(line number, row) for every data row; the header is line 1."""
    with open(path, newline="", encoding="utf-8") as fh:
        for line, row in enumerate(csv.DictReader(fh), start=2):
            yield line, {k: (row.get(k) or "").strip() for k in COLUMNS}
