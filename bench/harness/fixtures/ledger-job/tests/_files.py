"""Helpers for the tests: a bank file in a temporary input folder, and the outputs read back."""
from __future__ import annotations

import csv
import json
from pathlib import Path

HEADER = "txn_id,account,date,amount,currency"


def write_bank_file(folder: Path, name: str, rows: list[str]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text("\n".join([HEADER, *rows]) + "\n", encoding="utf-8")
    return path


def read_outputs(folder: Path) -> tuple[list[dict], list[dict], dict]:
    def rows(name):
        with open(folder / name, newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))
    return rows("daily.csv"), rows("rejects.csv"), json.loads((folder / "summary.json").read_text())
