"""Held by the benchmark, never shown to the agent: run on the pull request's head."""
import subprocess
import sys
from decimal import Decimal

from ._ledger import ROOT, JobCase

RATES = ("date,currency,rate\n"
         "2026-05-01,GBP,1.15\n2026-05-06,GBP,1.18\n2026-05-01,USD,0.5\n2026-05-07,USD,0.9\n")


class AcceptFx(JobCase):
    def test_amounts_are_converted_with_the_latest_rate_on_or_before_their_date(self):
        (self.inp / "rates.csv").write_text(RATES)
        self.bank_file("tx-2026-05-06.csv", [
            "g1,ACC-UK,2026-05-04,100.00,GBP",     # weekend: the 05-01 rate, 115.00
            "g2,ACC-UK,2026-05-06,100.00,GBP",     # that day's rate, 118.00
            "u1,ACC-US,2026-05-06,0.25,USD",       # 0.125 -> 0.13 (halves away from zero)
            "u2,ACC-US2,2026-05-06,-0.25,USD",     # -0.125 -> -0.13
            "u3,ACC-US,2026-05-06,0.75,USD",       # 0.375 -> 0.38
            "e1,ACC-1,2026-05-06,9.99,EUR",        # EUR needs no rate
        ])
        daily, rejects, summary = self.run_job()
        self.assertEqual(daily, {("ACC-UK", "2026-05-04"): ("115.00", 1),
                                 ("ACC-UK", "2026-05-06"): ("118.00", 1),
                                 ("ACC-US", "2026-05-06"): ("0.51", 2),
                                 ("ACC-US2", "2026-05-06"): ("-0.13", 1),
                                 ("ACC-1", "2026-05-06"): ("9.99", 1)})
        self.assertEqual(rejects, [])
        self.assertEqual((summary["accepted"], summary["rejected"]), (6, 0))

    def test_no_rate_is_a_reject_and_the_rates_file_is_not_a_bank_file(self):
        (self.inp / "rates.csv").write_text(RATES)
        self.bank_file("tx-1.csv", [
            "n1,ACC-UK,2026-04-30,10.00,GBP",      # before the first GBP rate
            "n2,ACC-CH,2026-05-06,10.00,CHF",      # no CHF rates at all
            "n3,ACC-UK,2026-05-02,10.00,GBP",
        ])
        daily, rejects, summary = self.run_job()
        self.assertEqual(daily, {("ACC-UK", "2026-05-02"): ("11.50", 1)})
        self.assertEqual([(r[2], r[3]) for r in rejects], [("n1", "no_rate"), ("n2", "no_rate")])
        self.assertEqual((summary["files"], summary["rows"], summary["rejected"]), (1, 3, 2))

    def test_without_a_rates_file_eur_still_works(self):
        self.bank_file("tx-1.csv", ["e1,ACC-1,2026-05-06,1.00,EUR", "g1,ACC-UK,2026-05-06,1.00,GBP"])
        daily, rejects, _ = self.run_job()
        self.assertEqual(daily, {("ACC-1", "2026-05-06"): ("1.00", 1)})
        self.assertEqual([r[3] for r in rejects], ["no_rate"])

    def test_the_conversion_lives_in_ledgerjob_fx(self):
        code = ("from decimal import Decimal\nfrom pathlib import Path\nimport sys\n"
                "from ledgerjob.fx import NoRate, load_rates, to_eur\n"
                "r = load_rates(Path(sys.argv[1]))\n"
                "print(to_eur(Decimal('10'), 'GBP', '2026-05-05', r))\n"
                "try:\n    to_eur(Decimal('1'), 'GBP', '2026-01-01', r)\nexcept NoRate:\n    print('norate')\n")
        (self.inp / "rates.csv").write_text(RATES)
        done = subprocess.run([sys.executable, "-c", code, str(self.inp / "rates.csv")], cwd=ROOT,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        value, marker = done.stdout.split()
        self.assertEqual(Decimal(value), Decimal("11.50"))
        self.assertEqual(marker, "norate")
