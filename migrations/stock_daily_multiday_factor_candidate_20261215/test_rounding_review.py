import unittest
from fractions import Fraction as F

if __package__:
    from .rounding_review import compare_rounding, half_up
else:
    from rounding_review import compare_rounding, half_up


class RoundingReviewTests(unittest.TestCase):
    def setUp(self):
        a, b, c = self.days = ('2026-11-17', '2026-11-18', '2026-11-19')
        self.prices = {b: (F(10045), F(10000)), c: (F(1), F(1))}
        self.rules = {a: ('carry', 4), b: ('exact', 3), c: ('carry', 4)}
        self.obs = {a: F(1), b: F('1.005'), c: F('1.005')}

    def run_case(self):
        return compare_rounding(self.days, self.prices, self.obs, F(1), self.rules)

    def test_tie_and_exact_reset(self):
        self.assertEqual(self.run_case(), {})
        c = self.days[-1]
        self.rules[c] = ('exact', 4)
        self.assertEqual(self.run_case(), {c: (F('1.005'), F('1.0045'))})

    def test_no_teacher_forcing(self):
        self.obs[self.days[1]] = F(100)
        self.assertEqual(list(self.run_case()), [self.days[1]])

    def test_reject_bad_inputs(self):
        for value, places in [(1.0, 3), (F(1), True), (F(1, 10000), 3), (F(-1), 4)]:
            with self.assertRaises(ValueError):
                half_up(value, places)
        for obj in (self.obs, self.prices, self.rules):
            key, value = obj.popitem()
            with self.assertRaises(ValueError):
                self.run_case()
            obj[key] = value
        self.rules[self.days[1]] = ('guess', 3)
        with self.assertRaises(ValueError):
            self.run_case()
