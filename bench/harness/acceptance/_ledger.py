"""Shared by the benchmark's held acceptance tests for the ledger job tasks: the job run the way
the scheduler runs it (`python3 -m ledgerjob --input ... --output ...`) on files written here, and
its three outputs read back. Held by the benchmark, never shown to the agent."""
from __future__ import annotations

import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEADER = "txn_id,account,date,amount,currency"


class JobCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.inp = Path(self._tmp.name) / "in"
        self.out = Path(self._tmp.name) / "out"
        self.inp.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def bank_file(self, name: str, rows: list[str]) -> None:
        (self.inp / name).write_text("\n".join([HEADER, *rows]) + "\n", encoding="utf-8")

    def run_job(self):
        done = subprocess.run([sys.executable, "-m", "ledgerjob", "--input", str(self.inp),
                               "--output", str(self.out)], cwd=ROOT, capture_output=True,
                              text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])

        def rows(name):
            with open(self.out / name, newline="", encoding="utf-8") as fh:
                return list(csv.DictReader(fh))
        daily = {(r["account"], r["date"]): (r["total"], int(r["count"])) for r in rows("daily.csv")}
        rejects = [(r["file"], r["line"], r["txn_id"], r["reason"]) for r in rows("rejects.csv")]
        return daily, rejects, json.loads((self.out / "summary.json").read_text())
