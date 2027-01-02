from datetime import date, datetime, timedelta, timezone
import unittest

from evidence_time import Evidence, assess, cutoff

DAY = date(2026, 11, 19)
AT = datetime(2026, 11, 19, 7, 30, tzinfo=timezone.utc)


class EvidenceTests(unittest.TestCase):
    def test_cutoff_is_beijing_and_inclusive(self):
        self.assertEqual(cutoff(DAY), AT)
        self.assertEqual(assess(DAY, [Evidence(DAY, available_at=AT)]), ())
        after = AT + timedelta(microseconds=1)
        self.assertIn("late_availability", assess(DAY, [Evidence(DAY, available_at=after)]))

    def test_announcement_index_not_access(self):
        early = datetime.fromisoformat("2026-11-16T17:41:49+08:00")
        proof = Evidence(date(2026, 11, 16), indexed_at=early, issue_day=date(2026, 11, 17))
        self.assertEqual(assess(DAY, [proof]), ("availability_unverified",))
        late = Evidence(date(2026, 11, 18), issue_day=date(2026, 11, 20),
                        indexed_at=datetime.fromisoformat("2026-11-19T18:57:59+08:00"))
        self.assertEqual(set(assess(DAY, [late])),
                         {"late_index", "future_issue_day", "availability_unverified"})

    def test_issue_day_does_not_imply_midnight(self):
        self.assertEqual(assess(DAY, [Evidence(DAY, issue_day=DAY)]),
                         ("availability_unverified",))

    def test_total_and_float_are_separate(self):
        issued = Evidence(date(2026, 11, 16), available_at=AT)
        listed = Evidence(date(2026, 11, 20), available_at=AT)
        self.assertFalse(assess(DAY, [issued]))
        self.assertEqual(assess(DAY, [issued, listed]), ("not_effective",))

    def test_all_inputs_required(self):
        good = Evidence(DAY, available_at=AT)
        unknown = Evidence(None)
        self.assertEqual(assess(DAY, [unknown, good]), assess(DAY, [good, unknown]))
        self.assertEqual(set(assess(DAY, [good, unknown])),
                         {"availability_unverified", "effective_day_unverified"})
        with self.assertRaises(ValueError):
            assess(DAY, [])

    def test_dates_and_naive_times_rejected(self):
        for bad in (AT.replace(tzinfo=None), DAY, "2026-11-19"):
            with self.assertRaises(ValueError):
                assess(DAY, [Evidence(DAY, indexed_at=bad)])
            with self.assertRaises(ValueError):
                assess(DAY, [Evidence(DAY, available_at=bad)])
        for bad in (AT, "2026-11-19"):
            with self.assertRaises(ValueError):
                assess(DAY, [Evidence(bad)])
    def test_yield_requires_timed_price_shares_coverage_and_payments(self):
        from decimal import Decimal
        from dividend_review import Payment
        from timed_dividend import review_as_of

        sym = "688213.SH"
        ex = date(2026, 5, 8)
        payment = Payment(sym, date(2026, 5, 7), ex, (date(2025, 12, 31),), Decimal(100))
        known = Evidence(DAY, available_at=AT)
        options = dict(volume=100, quote=known, shares_source=known, coverage=known,
                       payment_sources={ex: [Evidence(ex, available_at=AT)]})

        def check(**edits):
            return review_as_of(sym, DAY, Decimal(10), 1000, [payment], **(options | edits))

        self.assertEqual(check().percent, 1)
        for name in ("quote", "shares_source", "coverage"):
            self.assertIsNone(check(**{name: Evidence(DAY)}).percent)
        self.assertIsNone(check(payment_sources={ex: [Evidence(ex)]}).cash)
        self.assertIsNone(check(quote=Evidence(ex, available_at=AT)).percent)
        self.assertIn("shares_day_mismatch", check(shares_source=Evidence(
            date(2026, 1, 1), available_at=AT)).status)
        self.assertIn("payment_day_mismatch", check(payment_sources={
            ex: [Evidence(date(2026, 4, 1), available_at=AT)]}).status)
        self.assertIsNone(check(coverage=Evidence(ex, available_at=AT)).percent)
        with self.assertRaises(ValueError):
            check(payment_sources={})
        with self.assertRaises(ValueError):
            check(payment_sources={ex: []})
        with self.assertRaises(ValueError):
            check(payment_sources={ex: [known], DAY: [known]})

    def test_conflicting_metadata_requires_review(self):
        at_cutoff = Evidence(DAY, indexed_at=AT, available_at=AT)
        self.assertFalse(assess(DAY, [at_cutoff]))
        indexed_later = Evidence(DAY, issue_day=DAY + timedelta(days=1),
                                 indexed_at=AT + timedelta(seconds=1), available_at=AT)
        self.assertEqual(assess(DAY, [indexed_later]), ("future_issue_day", "late_index"))
