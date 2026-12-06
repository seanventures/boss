import json
import tempfile
import unittest
from pathlib import Path

from ledgerjob import run
from tests._files import read_outputs, write_bank_file


class Redelivery(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.inp = Path(self._tmp.name) / "in"
        self.out = Path(self._tmp.name) / "out"

    def tearDown(self):
        self._tmp.cleanup()

    def test_a_re_sent_file_does_not_double_the_totals(self):
        rows = ["t1,ACC-1,2026-03-02,100.00,EUR", "t2,ACC-1,2026-03-02,-20.00,EUR"]
        write_bank_file(self.inp, "tx-2026-03-02.csv", rows)
        write_bank_file(self.inp, "tx-2026-03-02-resend.csv", rows + ["t3,ACC-1,2026-03-02,1.00,EUR"])
        summary = run(self.inp, self.out)
        daily, rejects, _ = read_outputs(self.out)
        self.assertEqual(daily, [{"account": "ACC-1", "date": "2026-03-02", "total": "81.00",
                                  "count": "3"}])
        self.assertEqual(rejects, [], "a duplicate is not a reject")
        self.assertEqual((summary["accepted"], summary["duplicates"], summary["rejected"]), (3, 2, 0))

    def test_the_first_copy_wins(self):
        write_bank_file(self.inp, "tx-a.csv", ["t1,ACC-1,2026-03-02,10.00,EUR"])
        write_bank_file(self.inp, "tx-b.csv", ["t1,ACC-1,2026-03-02,99.00,EUR"])
        run(self.inp, self.out)
        daily, _, summary = read_outputs(self.out)
        self.assertEqual(daily[0]["total"], "10.00")
        self.assertEqual(summary["duplicates"], 1)
        self.assertEqual(json.loads((self.out / "summary.json").read_text())["files"], 2)

    def test_duplicates_within_one_file_still_count(self):
        write_bank_file(self.inp, "tx-a.csv", ["t1,ACC-1,2026-03-02,10.00,EUR"] * 3)
        summary = run(self.inp, self.out)
        self.assertEqual((summary["accepted"], summary["duplicates"]), (1, 2))
