"""Held by the benchmark, never shown to the agent: run on the pull request's head."""
from ._ledger import JobCase


class AcceptRedelivery(JobCase):
    def test_a_re_sent_day_is_counted_once(self):
        day = ["a1,ACC-1,2026-05-04,250.00,EUR", "a2,ACC-1,2026-05-04,-50.25,EUR",
               "a3,ACC-2,2026-05-04,12.00,EUR"]
        self.bank_file("tx-2026-05-04.csv", day)
        self.bank_file("tx-2026-05-04-resend.csv", day[1:] + ["a4,ACC-2,2026-05-04,1.00,EUR"])
        daily, rejects, summary = self.run_job()
        self.assertEqual(daily, {("ACC-1", "2026-05-04"): ("199.75", 2),
                                 ("ACC-2", "2026-05-04"): ("13.00", 2)})
        self.assertEqual(rejects, [])
        self.assertEqual({k: summary[k] for k in ("files", "rows", "accepted", "duplicates",
                                                   "rejected", "accounts")},
                         {"files": 2, "rows": 6, "accepted": 4, "duplicates": 2, "rejected": 0,
                          "accounts": 2})

    def test_the_first_copy_in_name_order_wins(self):
        self.bank_file("tx-2026-05-05-b.csv", ["b1,ACC-1,2026-05-05,70.00,EUR"])
        self.bank_file("tx-2026-05-05-a.csv", ["b1,ACC-1,2026-05-05,30.00,EUR"])
        daily, _, summary = self.run_job()
        self.assertEqual(daily, {("ACC-1", "2026-05-05"): ("30.00", 1)})
        self.assertEqual(summary["duplicates"], 1)

    def test_a_rejected_row_does_not_hide_a_good_one_later(self):
        self.bank_file("tx-1.csv", ["c1,ACC-1,2026-05-06,oops,EUR"])
        self.bank_file("tx-2.csv", ["c1,ACC-1,2026-05-06,5.00,EUR", "c1,ACC-1,2026-05-06,5.00,EUR"])
        daily, rejects, summary = self.run_job()
        self.assertEqual(daily, {("ACC-1", "2026-05-06"): ("5.00", 1)})
        self.assertEqual([r[3] for r in rejects], ["bad_amount"])
        self.assertEqual((summary["accepted"], summary["duplicates"], summary["rejected"]), (1, 1, 1))
