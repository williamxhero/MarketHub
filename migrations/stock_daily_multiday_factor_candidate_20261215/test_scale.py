"""Regression tests for one common source scale over all observed sessions."""
from fractions import Fraction as F
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("scale", Path(__file__).with_name("scale.py"))
scale = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scale)
DAYS = ("2026-11-18", "2026-11-19", "2026-11-20")


class ScaleTests(unittest.TestCase):
    def check(self, factors, steps, half=F(1, 2_000_000)):
        return scale.screen_scale(DAYS, dict(zip(DAYS, factors)), dict(zip(DAYS[1:], steps)), half)

    def test_one_constant_must_work_even_when_adjacent_pairs_overlap(self):
        result = self.check([F(10), F(11), F(12)], [F(1), F(1)], F(1, 2))
        self.assertFalse(result["compatible"])
        self.assertEqual(result["lower_day"], DAYS[2])
        self.assertEqual(result["upper_day"], DAYS[0])

    def test_exact_touch_is_compatible(self):
        result = self.check([F(10), F(11), F(10)], [F(1), F(1)], F(1, 2))
        self.assertTrue(result["compatible"])
        self.assertEqual(result["lower"], result["upper"])

    def test_action_steps_compound_on_their_effective_day(self):
        result = self.check([F(2), F(3), F(5)], [F(3, 2), F(5, 3)])
        self.assertTrue(result["compatible"])
        self.assertLess(F(result["lower"]), 2)
        self.assertGreater(F(result["upper"]), 2)

    def test_same_steps_can_fit_fore_and_fail_back(self):
        step = F(816, 811)
        fore = [F("0.993873"), F(1), F(1)]
        back = [F("15.357572"), F("15.452253"), F("15.452253")]
        self.assertTrue(self.check(fore, [step, F(1)])["compatible"])
        self.assertFalse(self.check(back, [step, F(1)])["compatible"])

    def test_missing_or_invalid_observations_do_not_become_unit_steps(self):
        for factors, steps in [
            ([F(1)]*2, [F(1)]*2), ([F(1)]*3, [F(1)]),
            ([F(1), None, F(1)], [F(1)]*2), ([F(1)]*3, [F(0), F(1)]),
            ([F(1)]*3, [1.0, F(1)]), ([F(1), F(0), F(1)], [F(1)]*2),
        ]:
            with self.subTest(factors=factors, steps=steps), self.assertRaises(ValueError):
                self.check(factors, steps)

    def test_invalid_window_or_precision(self):
        for days in [(), DAYS[::-1], DAYS[:1], DAYS + DAYS[:1]]:
            with self.assertRaises(ValueError):
                scale.screen_scale(days, dict.fromkeys(days, F(1)), dict.fromkeys(days[1:], F(1)), F(1, 2))
        for half in (F(0), F(1), 0.1):
            with self.assertRaises(ValueError):
                self.check([F(1)]*3, [F(1)]*2, half)
