from datetime import date
from decimal import Decimal
from fractions import Fraction
import unittest

from dividend_review import Payment, Review, review


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.symbol = "600989.SH"
        self.day = date(2026, 11, 19)

    def event(self, periods=("2025-12-31",), ex="2026-04-28", record="2026-04-27", **kw):
        return Payment(self.symbol, date.fromisoformat(record), date.fromisoformat(ex),
                       tuple(date.fromisoformat(x) if x else None for x in periods),
                       Decimal("30.12"), **kw)

    def run_case(self, *events):
        return review(self.symbol, self.day, Decimal("3.12"), 1000, events, volume=1)

    def test_two_classes_or_periods_count_amount_once(self):
        result = self.run_case(self.event(("2025-12-31", "2026-03-31")))
        self.assertEqual(result.percent, Fraction(251, 260))
        with self.assertRaises(ValueError):
            self.run_case(self.event(), self.event())

    def test_no_zero_imputation(self):
        self.assertEqual(self.run_case().status, "no_event")
        outside = self.event(("2025-09-30",))
        self.assertEqual(self.run_case(outside).status, "outside")
        self.assertIsNone(self.run_case(outside).percent)
        self.assertEqual(self.run_case(self.event((None,))).status, "unknown_period")

    def test_unallocated_split_and_exact_components(self):
        periods = ("2025-09-30", "2025-12-31")
        self.assertEqual(self.run_case(self.event(periods)).status, "unallocated")
        split = self.event(periods, amounts=(Decimal("21"), Decimal("9.12")))
        self.assertEqual(self.run_case(split).cash, Fraction("9.12"))
        with self.assertRaises(ValueError):
            self.run_case(self.event(periods, amounts=(Decimal("21"), Decimal("10"))))

    def test_anniversary_requires_explicit_policy(self):
        event = self.event(("2025-11-19",))
        self.assertEqual(self.run_case(event).status, "ambiguous_boundary")
        self.assertEqual(review(self.symbol, self.day, Decimal(1), 10, [event], volume=1,
                                include_period_start=False).status, "outside")
        self.assertEqual(review(self.symbol, self.day, Decimal(1), 10, [event], volume=1,
                                include_period_start=True).status, "eligible")

    def test_closed_ex_date_and_leap_day(self):
        event = self.event(("2025-09-30",), "2025-11-19", "2025-11-18")
        self.assertEqual(self.run_case(event).status, "outside")
        event = self.event(("2023-03-31",), "2024-02-29", "2024-02-28")
        self.assertEqual(review(self.symbol, date(2024, 2, 29), Decimal(4), 10, [event], volume=1).status, "eligible")

    def test_invalid_evidence_fails(self):
        for event in (self.event(("2025-12-31",)*2), self.event(("2026-12-31",)),
                      self.event((),), self.event(record="2026-04-28")):
            with self.assertRaises(ValueError):
                self.run_case(event)
        for symbol in ("920001.BJ", "689009.SH", "399001.SZ", "600989.SZ", "600989.SH "):
            with self.assertRaises(ValueError):
                review(symbol, self.day, Decimal(4), 10, [], volume=1)
        for price, shares in [(Decimal("NaN"), 10), (4.0, 10), (Decimal(4), True), (Decimal(4), 0)]:
            with self.assertRaises(ValueError):
                review(self.symbol, self.day, price, shares, [], volume=1)

    def test_actual_two_rate_total(self):
        event = Payment(self.symbol, date(2026, 4, 27), date(2026, 4, 28),
                        (date(2025, 12, 31),), Decimal("3054557999.96"))
        self.assertEqual(self.run_case(event).cash, Fraction("3054557999.96"))
        with self.assertRaises(ValueError):
            self.run_case(event, event)

    def test_suspended(self):
        status = review("605255.SH", date(2026, 11, 18), Decimal("73.82"),
                        134080000, [], volume=0)
        self.assertEqual(status, Review("no_trade"))
        unknown = review("605255.SH", date(2026, 11, 18), Decimal("73.82"),
                         134080000, [], volume=None)
        self.assertEqual(unknown, Review("volume_unverified"))
        self.assertIsNone(unknown.percent)

    def test_window_edges(self):
        for sym, record, ex, end, expected in [
            ("002385.SZ", "2025-11-17", "2025-11-18", "2025-09-30", ["outside", "no_event"]),
            ("002281.SZ", "2026-11-18", "2026-11-19", "2026-06-30", ["no_event", "eligible"]),
        ]:
            payment = Payment(sym, date.fromisoformat(record), date.fromisoformat(ex),
                              (date.fromisoformat(end),), Decimal(1))
            self.assertEqual([review(sym, date(2026, 11, day), Decimal(1), 1,
                                     [payment], volume=1).status for day in (18, 19)], expected)
        for d, state in [(27, "no_event"), (28, "outside")]:
            event = self.event(("2022-12-31",), f"2023-02-{d}", "2023-02-24")
            self.assertEqual(review(self.symbol, date(2024, 2, 29), Decimal(1), 1,
                                    [event], volume=1).status, state)

    def test_hold_entire_security(self):
        other = self.event(ex="2026-05-20", record="2026-05-19")
        mixed = self.event(("2025-12-31", "2025-09-30"))
        self.assertIsNone(self.run_case(other, mixed).percent)
        self.assertEqual(self.run_case(self.event((None, "2025-11-19"))).status,
                         "ambiguous_boundary+unknown_period")

    def test_frozen_302_prefix_and_positive_volume(self):
        self.assertEqual(review("302132.SZ", self.day, Decimal(1), 1, [], volume=1).status,
                         "no_event")
        for invalid in (-1, True, 1.0):
            with self.assertRaises(ValueError):
                review(self.symbol, self.day, Decimal(1), 1, [], volume=invalid)
