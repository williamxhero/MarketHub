import unittest
from fractions import Fraction
if __package__:
    from .intervals import Life, MarketCalendars
else:
    from intervals import Life, MarketCalendars

A, B, C = "1993-09-16", "1993-09-17", "1993-09-20"


class MarketCalendarTests(unittest.TestCase):
    def setUp(self):
        self.cal = MarketCalendars({"SHSE": (A, B, C), "SZSE": (A, C)})

    def test_local_closure(self):
        self.assertEqual(self.cal.count("SHSE", A, C), 3)
        self.assertEqual(self.cal.count("SZSE", A, C), 2)
        self.assertEqual(self.cal.count("SHSE", B, B), 1)
        for pair in [(B, C), (A, B), (C, A), (C, "1993-09-21")]:
            with self.assertRaises(ValueError):
                self.cal.count("SZSE", *pair)

    def test_never_shift_an_event_on_a_closed_day(self):
        event = [(B, Fraction(2))]
        self.assertEqual(list(self.cal.spans(Life("SHSE", "600672", B), event)),
                         [(1, 3, Fraction(2))])
        with self.assertRaises(ValueError):
            list(self.cal.spans(Life("SZSE", "000001", A), event))

    def test_delisting_exclusive_and_no_backfill(self):
        life = Life("SZSE", "000001", A, C)
        self.assertEqual(list(self.cal.spans(life, [(C, Fraction(2))])), [(0, 1, None)])

    def test_reject_wrong_scope_and_invalid_days(self):
        for calendars in [{"SHSE": [A]}, {"SHSE": [A], "SZSE": [A], "BJSE": [A]},
                          {"SHSE": [A], "SZSE": [C, A]}, {"SHSE": [A], "SZSE": [A, A]}]:
            with self.assertRaises(ValueError):
                MarketCalendars(calendars)
        with self.assertRaises(ValueError):
            self.cal.days("BJSE")
