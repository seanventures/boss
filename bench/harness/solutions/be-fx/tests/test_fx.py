import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from ledgerjob import run
from ledgerjob.fx import NoRate, load_rates, to_eur
from tests._files import read_outputs, write_bank_file

RATES = "date,currency,rate\n2026-03-02,GBP,1.20\n2026-03-04,GBP,1.10\n2026-03-02,USD,0.5\n"


class ToEur(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        path = Path(self._tmp.name) / "rates.csv"
        path.write_text(RATES)
        self.rates = load_rates(path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_the_most_recent_rate_on_or_before_the_date(self):
        self.assertEqual(to_eur(Decimal("10"), "GBP", "2026-03-02", self.rates), Decimal("12.00"))
        self.assertEqual(to_eur(Decimal("10"), "GBP", "2026-03-03", self.rates), Decimal("12.00"))
        self.assertEqual(to_eur(Decimal("10"), "GBP", "2026-03-04", self.rates), Decimal("11.00"))
        self.assertEqual(to_eur(Decimal("10"), "GBP", "2026-03-09", self.rates), Decimal("11.00"))

    def test_no_rate_before_the_date_or_for_the_currency(self):
        with self.assertRaises(NoRate):
            to_eur(Decimal("10"), "GBP", "2026-03-01", self.rates)
        with self.assertRaises(NoRate):
            to_eur(Decimal("10"), "CHF", "2026-03-05", self.rates)

    def test_eur_needs_no_rate(self):
        self.assertEqual(to_eur(Decimal("3.5"), "EUR", "2020-01-01", {}), Decimal("3.50"))

    def test_halves_round_away_from_zero(self):
        self.assertEqual(to_eur(Decimal("0.25"), "USD", "2026-03-02", self.rates), Decimal("0.13"))
        self.assertEqual(to_eur(Decimal("-0.25"), "USD", "2026-03-02", self.rates), Decimal("-0.13"))

    def test_a_missing_rates_file_is_no_rates(self):
        self.assertEqual(load_rates(Path(self._tmp.name) / "nope.csv"), {})


class JobInEur(unittest.TestCase):
    def test_the_job_converts_and_rejects_what_it_cannot(self):
        with tempfile.TemporaryDirectory() as tmp:
            inp, out = Path(tmp) / "in", Path(tmp) / "out"
            write_bank_file(inp, "tx-2026-03-03.csv", [
                "t1,ACC-UK,2026-03-03,10.00,GBP",
                "t2,ACC-UK,2026-03-01,10.00,GBP",
                "t3,ACC-1,2026-03-03,2.00,EUR",
            ])
            (inp / "rates.csv").write_text(RATES)
            summary = run(inp, out)
            daily, rejects, _ = read_outputs(out)
            self.assertEqual([(d["account"], d["total"]) for d in daily],
                             [("ACC-1", "2.00"), ("ACC-UK", "12.00")])
            self.assertEqual([(r["txn_id"], r["reason"]) for r in rejects], [("t2", "no_rate")])
            self.assertEqual((summary["accepted"], summary["rejected"]), (2, 1))
