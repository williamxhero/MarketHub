from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
import unittest

from dividend_review import Payment
from evidence_time import Evidence
from bound_review import Original, Receipt, bind, review_bound


class BoundTests(unittest.TestCase):
    def setUp(self):
        self.symbol = "688130.SH"
        self.day = date(2026, 11, 19)
        self.ex = date(2026, 5, 8)
        payment = Payment(self.symbol, date(2026, 5, 7), self.ex,
                          (date(2025, 12, 31),), Decimal("100"))
        self.args = (self.symbol, self.day, Decimal("10"), 1000, [payment])
        self.orig = Original(b"old", sha256(b"old").hexdigest())
        self.sources = {k: [(self.orig, "/rows/0/"+k)]
                        for k in ("quote", "shares", "coverage", "payment/2026-05-08")}
        self.keys = bind(*self.args, volume=2, sources=self.sources)
        t = datetime(2026, 11, 19, 7, tzinfo=timezone.utc)
        self.receipts = {key: Receipt(key, Evidence(self.ex if role.startswith("payment/")
                                                   else self.day, available_at=t))
                         for role, key in self.keys.items()}

    def run_bound(self, args=None, **changes):
        opts = dict(volume=2, sources=self.sources, receipts=self.receipts)
        return review_bound(*(args or self.args), **(opts | changes))

    def test_exact_and_missing(self):
        self.assertEqual(self.run_bound().percent, 1)
        self.assertIsNone(self.run_bound(receipts={}).percent)
        with self.assertRaises(ValueError):
            Original(b"revised", self.orig.sha256)

    def test_payment_changes_and_omissions(self):
        ev = self.args[-1][0]
        for changed in (replace(ev, cash=Decimal("101")), replace(ev, record=date(2026, 5, 6)),
                        replace(ev, periods=(date(2026, 3, 31),))):
            self.assertIsNone(self.run_bound((*self.args[:-1], [changed])).percent)
        no_events = {k:v for k,v in self.sources.items() if not k.startswith("payment/")}
        self.assertIn("unbound", self.run_bound((*self.args[:-1], []), sources=no_events).status)

    def test_wrong_version_locator_and_time(self):
        other = Original(b"new", sha256(b"new").hexdigest())
        for source in [(other, "/rows/0/shares"), (self.orig, "/rows/1/shares")]:
            self.assertIsNone(self.run_bound(sources=self.sources | {"shares": [source]}).percent)
        key = self.keys["shares"]
        with self.assertRaises(ValueError):
            self.run_bound(receipts=self.receipts | {key: self.receipts[self.keys["quote"]]})
        k = self.keys["payment/2026-05-08"]
        wrong = Receipt(k, self.receipts[key].timing)
        with self.assertRaises(ValueError):
            self.run_bound(receipts=self.receipts | {k: wrong})

    def test_changes_in_inputs(self):
        self.assertIsNone(self.run_bound(volume=3).percent)
        for idx, value in [(1, date(2026, 11, 20)), (2, Decimal(11)), (3, 1001)]:
            args = list(self.args)
            args[idx] = value
            self.assertIsNone(self.run_bound(args).percent)
        other = "600000.SH"
        self.assertIsNone(self.run_bound((other, *self.args[1:4],
                                         [replace(self.args[-1][0], symbol=other)])).percent)

    def test_payment_version_invalidates_coverage(self):
        revised = Original(b"revised", sha256(b"revised").hexdigest())
        role = "payment/2026-05-08"
        result = self.run_bound(sources=self.sources | {role: [(revised, "/rows/0/cash")]})
        self.assertEqual(result.status, "unbound:coverage,payment/2026-05-08")
        self.assertIsNone(result.percent)

    def test_empty_ledger_needs_its_own_coverage(self):
        args = (*self.args[:-1], [])
        refs = {k:v for k,v in self.sources.items() if not k.startswith("payment/")}
        keys = bind(*args, volume=2, sources=refs)
        t = self.receipts[self.keys["quote"]].timing
        receipts = {k: Receipt(k, t) for k in keys.values()}
        result = self.run_bound(args, sources=refs, receipts=receipts)
        self.assertEqual(result.status, "no_event")
        self.assertIsNone(result.cash)
        self.assertIsNone(result.percent)
        del receipts[keys["coverage"]]
        self.assertEqual(self.run_bound(args, sources=refs, receipts=receipts).status,
                         "unbound:coverage")

    def test_empty_ledger_rejects_out_of_scope_symbols(self):
        refs = {k: v for k, v in self.sources.items() if not k.startswith("payment/")}
        for symbol in ("900901.SH", "200002.SZ", "00001.HK", "920000.BJ", "689009.SH"):
            with self.subTest(symbol=symbol):
                args = (symbol, *self.args[1:4], [])
                with self.assertRaisesRegex(ValueError, "expected SH/SZ ordinary stock"):
                    bind(*args, volume=2, sources=refs)
                with self.assertRaisesRegex(ValueError, "expected SH/SZ ordinary stock"):
                    self.run_bound(args, sources=refs, receipts={})

    def test_paired_components_are_not_interchangeable(self):
        payment = replace(self.args[-1][0], periods=(date(2025, 9, 30), date(2025, 12, 31)),
                          amounts=(Decimal(40), Decimal(60)))
        args = (*self.args[:-1], [payment])
        keys = bind(*args, volume=2, sources=self.sources)
        other = replace(payment, amounts=tuple(reversed(payment.amounts)))
        swapped = bind(*self.args[:-1], [other], volume=2, sources=self.sources)
        self.assertNotEqual(keys["coverage"], swapped["coverage"])
