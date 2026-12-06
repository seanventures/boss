import unittest
from decimal import Decimal

from ledgerjob.transform import Reject, normalise

GOOD = {"txn_id": "t1", "account": "acc-1", "date": "2026-03-02", "amount": "-12.5",
        "currency": "eur"}


class Normalise(unittest.TestCase):
    def test_a_good_row(self):
        txn = normalise(GOOD)
        self.assertEqual((txn.account, txn.amount, txn.currency), ("ACC-1", Decimal("-12.5"), "EUR"))

    def test_bad_rows_say_why(self):
        cases = {"missing_txn_id": {"txn_id": " "}, "missing_account": {"account": ""},
                 "bad_date": {"date": "02/03/2026"}, "bad_amount": {"amount": "1,200.00"},
                 "unsupported_currency": {"currency": "EURO"}}
        for reason, change in cases.items():
            with self.subTest(reason=reason), self.assertRaises(Reject) as ctx:
                normalise({**GOOD, **change})
            self.assertEqual(ctx.exception.reason, reason)
