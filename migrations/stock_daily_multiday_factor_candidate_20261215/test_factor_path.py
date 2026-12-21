import unittest
from fractions import Fraction as F
if __package__:
    from .factor_path import screen_path
    from .scale import screen_scale
else:
    from factor_path import screen_path
    from scale import screen_scale

A, B, C = DAYS = ('2026-11-17', '2026-11-18', '2026-11-19')
PRICES = {B: (F(10), F(10)), C: (F(10), F(10))}
VALUES = {A: F(10), B: F(12), C: F(14)}


class PathTests(unittest.TestCase):
    def test_pairwise_is_insufficient(self):
        result = screen_path(DAYS, VALUES, PRICES, F(1), F(0))
        self.assertFalse(result["compatible"])
        self.assertEqual(result["first_empty"], C)
        self.assertEqual(result["pairwise_conflicts"], [])

    def test_all_conflicts_kept_without_reset(self):
        result = screen_path(DAYS, VALUES, PRICES, F(0), F(0))
        self.assertEqual(result["first_empty"], B)
        self.assertEqual(result["pairwise_conflicts"], [B, C])

    def test_prices_can_overlap_at_endpoint(self):
        prices = {B: (F(11), F(10)), C: (F(10), F(11))}
        self.assertTrue(screen_path(DAYS, dict.fromkeys(DAYS,F(1)), prices, F(0), F(1,2))["compatible"])

    def test_ratio_direction(self):
        prices = {B: (F(12), F(10)), C: (F(14), F(12))}
        self.assertTrue(screen_path(DAYS, VALUES, prices, F(0), F(0))["compatible"])

    def test_zero_price_uncertainty_matches_full_scale_intersection(self):
        for p in range(8, 16):
            for q in range(8, 16):
                steps = {B: F(p,10), C: F(q,10)}
                expected = screen_scale(DAYS, VALUES, steps, F(1))
                actual = screen_path(DAYS, VALUES, {B:(F(p),F(10)), C:(F(q),F(10))}, F(1), F(0))
                self.assertEqual(actual["compatible"], expected["compatible"])

    def test_reject_incomplete_or_invalid_even_after_failure(self):
        for days, factors, prices, half in [
            (DAYS, {A:F(1)}, PRICES, F(0)),
            (DAYS, VALUES, {C:PRICES[C]}, F(0)),
            (DAYS, VALUES, {**PRICES, C:(F(0),F(1))}, F(0)),
            (DAYS, VALUES, PRICES, F(-1)),
            (DAYS, VALUES, PRICES, 0.1),
            (DAYS, VALUES, PRICES, F(10)),
            (DAYS[::-1], VALUES, PRICES, F(0)),
        ]:
            with self.assertRaises(ValueError):
                screen_path(days, factors, prices, F(0), half)
