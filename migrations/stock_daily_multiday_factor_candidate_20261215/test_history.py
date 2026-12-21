import unittest
from fractions import Fraction as F

if __package__:
    from .history import Life, expand
else:
    from history import Life, expand

D = ("2026-11-18", "2026-11-19", "2026-11-20")
A = ("SHSE", "600000")
B = ("SZSE", "000001")


class HistoryTests(unittest.TestCase):
    def test_enter_exit_and_missing_quote_are_distinct(self):
        lives = [Life(*A, D[0], D[1]), Life(*B, D[1])]
        events = {A: [(D[0], F(2))], B: [(D[1], F(3)), (D[2], F(4))]}
        rows = list(expand(D, lives, events, {D[0]: {A: True}, D[1]: {B: False}, D[2]: {}}))
        self.assertEqual(rows, [(D[0], *A, F(2), "traded"), (D[1], *B, F(3), "zero_volume"),
                                (D[2], *B, F(4), "missing_quote")])

    def test_never_backfill_from_future(self):
        self.assertRaises(ValueError, list, expand(D, [Life(*A, D[0])], {A: [(D[1], F(1))]},
                                                  {d: {} for d in D}))

    def test_extra_traded_key_or_incomplete_dates(self):
        for quotes in ({d: {B: True} for d in D}, {D[0]: {A: True}}):
            with self.assertRaises(ValueError):
                list(expand(D, [Life(*A, D[0])], {A: [(D[0], F(1))]}, quotes))

    def test_event_order_values_and_keys(self):
        for events in ([], [(D[0], F(1))]*2, [(D[0], 1.0)], [(D[0], F(0))],
                       [(D[1], F(1)), (D[0], F(1))], [(D[0], F(1)), ("2026-11-21", F(1))]):
            with self.assertRaises(ValueError):
                list(expand(D, [Life(*A, D[0])], {A: events}, {d: {} for d in D}))

    def test_invalid_life_or_duplicate(self):
        for lives in ([Life("BJSE", "920001", D[0])], [Life(*A, D[0])]*2, [Life(*A, D[1], D[1])]):
            with self.assertRaises(ValueError):
                list(expand(D, lives, {A: [(D[0], F(1))]}, {d: {} for d in D}))

class SpanTests(unittest.TestCase):
    def spans(self, life, events, days=D):
        if __package__:
            from .intervals import Calendar
        else:
            from intervals import Calendar
        return list(Calendar(days).spans(life, events))

    def test_early_gap_is_not_silently_filled(self):
        self.assertEqual(self.spans(Life(*A, D[0]), [(D[1], F(2))]),
                         [(0, 1, None), (1, 3, F(2))])
        self.assertEqual(self.spans(Life(*A, D[0]), []), [(0, 3, None)])

    def test_end_exclusive_and_predecessor_history(self):
        self.assertEqual(self.spans(Life(*A, D[1], D[2]),
                                    [(D[0], F(9)), (D[1], F(1))]), [(1, 2, F(1))])
        self.assertEqual(self.spans(Life(*A, D[1], D[2]), [(D[0], F(9))]), [(1, 2, None)])

    def test_calendar_holes_no_future_snap(self):
        with self.assertRaises(ValueError):
            self.spans(Life(*A, D[0]), [(D[1], F(1))], [D[0], D[2]])

    def test_interval_rejects_ambiguous_inputs(self):
        for days in ([], D[::-1], [D[0], D[0]]):
            with self.assertRaises(ValueError):
                self.spans(Life(*A, D[0]), [], days)
        with self.assertRaises(ValueError):
            self.spans(Life(*A, D[0]), [(D[0], F(1)), (D[0], F(2))])


class IdentityTests(unittest.TestCase):
    def test_cannot_seed_a_new_identity_from_pre_listing_factor(self):
        with self.assertRaises(ValueError):
            list(expand(D, [Life(*A, D[1])], {A: [(D[0], F(9))]}, {d: {} for d in D}))
