from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal as D, localcontext
from fractions import Fraction
from hashlib import sha256
import unittest

from bound_review import Original, Receipt, bind
from dividend_review import Payment
from evidence_time import Evidence
from entitlement_review import ClassTerms, Allocation, reconcile, bind_classes, review_classes


class ClassTests(unittest.TestCase):
    @staticmethod
    def a_only(payment, rows):
        return Allocation(payment, rows, frozenset({"A"}))

    def setUp(self):
        self.day = date(2026, 11, 19)
        self.ex = date(2026, 9, 4)
        self.pay = Payment("603259.SH", date(2026, 9, 3), self.ex,
                           (date(2026, 6, 30),), D("1256425297.65"))
        self.a = ClassTerms("A", self.pay.record, 2473280246, 9701231, D(".51"), "CNY")
        self.h = ClassTerms("H", date(2026, 8, 26), 510476909, 20148900, D(".51"), "CNY")
        self.b = ClassTerms("B", self.pay.record, 100000, 1000, D(".51"), "CNY")
        self.plan = self.a_only(self.pay, (self.a,))
        self.counts = {"A": 2463579015}
        self.args = (self.pay.symbol, self.day, D("10"), 3000000000)
        obj = Original(b"example", sha256(b"example").hexdigest())
        self.sources = {k: [(obj, k)] for k in (
            "shares", "quote", "coverage", "payment/2026-09-04", "class/2026-09-04/A")}

    def keys(self, plan=None):
        return bind_classes(*self.args, [plan or self.plan], volume=1, sources=self.sources)

    def receipts(self):
        times = {"payment/2026-09-04": self.pay.ex, "class/2026-09-04/A": self.a.record}
        t = datetime(2026, 11, 19, 7, tzinfo=timezone.utc)
        return {key: Receipt(key, Evidence(times.get(role, self.day), available_at=t))
                for role, key in self.keys().items()}

    def run_check(self, receipts, plan=None):
        return review_classes(*self.args, [plan or self.plan], volume=1,
                              sources=self.sources, receipts=receipts)

    def test_exact_a_total_under_small_decimal_context(self):
        with localcontext() as ctx:
            ctx.prec = 4
            self.assertEqual(reconcile(self.plan), self.counts)
            result = self.run_check(self.receipts())
        expected_cash = Fraction(self.pay.cash)
        self.assertEqual(result.status, "eligible")
        self.assertEqual(result.cash, expected_cash)
        self.assertEqual(result.percent, expected_cash * 100 / (Fraction(10) * self.args[3]))

    def test_mismatched_cash_and_invalid_a_basis(self):
        for a in (replace(self.a, excluded=0), replace(self.a, issued=524108541),
                  replace(self.a, currency="HKD"), replace(self.a, issued=True),
                  replace(self.a, rate=D("NaN")), replace(self.a, excluded=-1)):
            with self.subTest(a=a), self.assertRaises(ValueError):
                reconcile(self.a_only(self.pay, (a,)))
        with self.assertRaises(ValueError):
            reconcile(self.a_only(replace(self.pay, cash=D("1256425297.64")), (self.a,)))

    def test_only_one_a_class_and_one_report_period_are_supported(self):
        for rows in ((), (self.h,), (self.b,), (self.a, self.a),
                     (replace(self.a, record=self.h.record),)):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                reconcile(self.a_only(self.pay, rows))
        with self.assertRaises(ValueError):
            reconcile(replace(self.plan, payment=replace(self.pay, periods=(None, self.day))))
        with self.assertRaises(ValueError):
            reconcile(Allocation(self.pay, (self.a, self.h), frozenset({"A", "H"})))

    def test_round_once_to_fen(self):
        a = replace(self.a, issued=604384659, excluded=0, rate=D(".069"))
        pay = replace(self.pay, cash=D("41702541.47"))
        self.assertEqual(reconcile(self.a_only(pay, (a,))), {"A": 604384659})
        for cash in ("41702541.46", "41702541.471", "52473824.42"):
            with self.subTest(cash=cash), self.assertRaises(ValueError):
                reconcile(self.a_only(replace(pay, cash=D(cash)), (a,)))

    def test_rebinding_same_total_a_shares_invalidates_receipt(self):
        keys = self.keys()
        changed = replace(self.a, issued=self.a.issued + 1, excluded=self.a.excluded + 1)
        plan = self.a_only(self.pay, (changed,))
        new = self.keys(plan)
        self.assertNotEqual(keys["coverage"], new["coverage"])
        self.assertNotEqual(keys["class/2026-09-04/A"], new["class/2026-09-04/A"])
        self.assertIsNone(self.run_check(self.receipts(), plan).percent)
        with self.assertRaises(ValueError):
            self.keys(self.a_only(self.pay, (replace(self.a, record=self.ex),)))

    def test_changed_source_or_legacy_receipts(self):
        keys = self.keys()
        old = bind(*self.args, [self.pay], volume=1,
                   sources={k: v for k, v in self.sources.items() if not k.startswith("class/")})
        self.assertNotEqual(old["coverage"], keys["coverage"])
        self.sources["class/2026-09-04/A"][0] = (self.sources["shares"][0][0], "other page")
        self.assertNotEqual(self.keys()["coverage"], keys["coverage"])

    def test_receipt_dates_not_interchangeable(self):
        receipts = self.receipts()
        key = self.keys()["class/2026-09-04/A"]
        receipts[key] = Receipt(key, Evidence(self.ex))
        with self.assertRaises(ValueError):
            self.run_check(receipts)
        receipts[key] = Receipt(key, Evidence(self.a.record))
        self.assertEqual(self.run_check(receipts).status, "availability_unverified")
        del receipts[key]
        self.assertIn("class/2026-09-04/A", self.run_check(receipts).status)

    def test_out_of_scope_symbols_and_empty_ledger(self):
        for sym in ("920001.BJ", "689009.SH", "900901.SH", "200002.SZ",
                    "00700.HK", "600989.SZ", "000001.SZ "):
            with self.subTest(sym=sym), self.assertRaises(ValueError):
                reconcile(replace(self.plan, payment=replace(self.pay, symbol=sym)))
            with self.subTest(sym=sym), self.assertRaises(ValueError):
                bind_classes(sym, *self.args[1:], [], volume=1,
                             sources={k: self.sources[k] for k in ("shares", "quote", "coverage")})

    def test_half_fen_tie_is_rounded_once(self):
        a = replace(self.a, issued=2, excluded=0, rate=D(".0025"))
        pay = replace(self.pay, cash=D(".01"))
        self.assertEqual(reconcile(self.a_only(pay, (a,))), {"A": 2})
        with self.assertRaises(ValueError):
            reconcile(self.a_only(replace(pay, cash=D(".005")), (a,)))

    def test_late_a_class_and_future_record(self):
        receipts = self.receipts()
        key = self.keys()["class/2026-09-04/A"]
        stamp = datetime(2026, 11, 19, 7, 30, 1, tzinfo=timezone.utc)
        receipts[key] = Receipt(key, Evidence(self.a.record, available_at=stamp))
        self.assertEqual(self.run_check(receipts).status, "late_availability")
        with self.assertRaises(ValueError):
            self.keys(self.a_only(self.pay, [replace(self.a, record=date(2026, 11, 20))]))

    def test_missing_coverage_cannot_hide_wrong_class_date(self):
        receipts = self.receipts()
        keys = self.keys()
        del receipts[keys["coverage"]]
        key = keys["class/2026-09-04/A"]
        receipts[key] = Receipt(key, Evidence(self.ex))
        with self.assertRaises(ValueError):
            self.run_check(receipts)

    def test_compatible_symbol_subclass(self):
        class Symbol(str):
            pass
        event = replace(self.pay, symbol=Symbol(self.pay.symbol))
        self.assertEqual(reconcile(replace(self.plan, payment=event)), self.counts)
