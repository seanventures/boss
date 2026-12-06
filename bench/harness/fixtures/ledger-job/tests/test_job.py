import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ledgerjob import run
from tests._files import read_outputs, write_bank_file


class Job(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.inp, self.out = self.tmp / "in", self.tmp / "out"

    def tearDown(self):
        self._tmp.cleanup()

    def test_daily_totals_per_account_and_day(self):
        write_bank_file(self.inp, "tx-2026-03-02.csv", [
            "t1,ACC-1,2026-03-02,100.00,EUR",
            "t2,ACC-1,2026-03-02,-20.50,EUR",
            "t3,ACC-2,2026-03-02,5,EUR",
            "t4,ACC-1,2026-03-01,1.25,EUR",
        ])
        summary = run(self.inp, self.out)
        daily, rejects, written = read_outputs(self.out)
        self.assertEqual(daily, [
            {"account": "ACC-1", "date": "2026-03-01", "total": "1.25", "count": "1"},
            {"account": "ACC-1", "date": "2026-03-02", "total": "79.50", "count": "2"},
            {"account": "ACC-2", "date": "2026-03-02", "total": "5.00", "count": "1"},
        ])
        self.assertEqual(rejects, [])
        self.assertEqual(summary, written)
        self.assertEqual(summary["accepted"], 4)
        self.assertEqual(summary["accounts"], 2)

    def test_bad_rows_are_rejected_with_their_line(self):
        write_bank_file(self.inp, "tx-2026-03-02.csv", [
            "t1,ACC-1,2026-03-02,oops,EUR",
            "t2,ACC-1,2026-03-02,1.00,EUR",
        ])
        run(self.inp, self.out)
        _, rejects, summary = read_outputs(self.out)
        self.assertEqual(rejects, [{"file": "tx-2026-03-02.csv", "line": "2", "txn_id": "t1",
                                    "reason": "bad_amount"}])
        self.assertEqual((summary["rejected"], summary["accepted"]), (1, 1))

    def test_a_repeated_row_in_one_file_counts_once(self):
        write_bank_file(self.inp, "tx-2026-03-02.csv", [
            "t1,ACC-1,2026-03-02,10.00,EUR",
            "t1,ACC-1,2026-03-02,10.00,EUR",
        ])
        run(self.inp, self.out)
        daily, _, summary = read_outputs(self.out)
        self.assertEqual(summary["accepted"], 1)
        self.assertEqual(daily[0]["total"], "10.00")

    def test_the_command_line(self):
        write_bank_file(self.inp, "tx-2026-03-02.csv", ["t1,ACC-1,2026-03-02,10.00,EUR"])
        (self.inp / "notes.txt").write_text("not a bank file")
        done = subprocess.run([sys.executable, "-m", "ledgerjob", "--input", str(self.inp),
                               "--output", str(self.out)], capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("1 accepted", done.stdout)
        missing = subprocess.run([sys.executable, "-m", "ledgerjob", "--input",
                                  str(self.tmp / "nope"), "--output", str(self.out)],
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(missing.returncode, 2)
