"""Offline tests for changes in relative factor scale."""
import unittest
from fractions import Fraction as F
from scale_breaks import relative_bounds, splits, maximum_overlap


class ScaleTests(unittest.TestCase):
    days = ('2026-11-18', '2026-11-19', '2026-11-20')

    def test_ratio(self):
        self.assertEqual(relative_bounds(F(5), F(3), F(1), F(1)), (F(1), F(3)))
        for args in [(F(1), F(2), F(1), F(0)), (F(1), F(1), F(0), F(-1)),
                     (F(1), F(1), F(0), F(1)), (1.0, F(2), F(0), F(0))]:
            with self.assertRaises(ValueError):
                relative_bounds(*args)

    def test_nonlocal_conflict(self):
        bounds = [(F(1), F(2)), (F(2), F(3)), (F(3), F(4))]
        whole, cuts = splits(self.days, bounds)
        self.assertIsNone(whole)
        self.assertEqual(cuts, {self.days[1]: (F(3, 2), F(3)),
                                self.days[2]: (F(3, 2), F(2))})

    def test_impossible_cut(self):
        a, b = (F(1), F(1)), (F(2), F(2))
        self.assertEqual(splits(self.days, [a, b, a]), (None, dict.fromkeys(self.days[1:])))
        self.assertEqual(splits(self.days, [a, a, b])[1][self.days[2]], b)

    def test_closed(self):
        self.assertEqual(maximum_overlap([(F(1), F(2)), (F(2), F(3)), (F(2), F(2))]), (3, F(2)))
        self.assertEqual(maximum_overlap([(F(4), F(4)), (F(1), F(1))]), (1, F(1)))

    def test_reject_bad_calendar_or_bounds(self):
        for days, bounds in [(self.days, []), (self.days[:1], [(F(1), F(1))]),
                             (self.days[::-1], [(F(1), F(1))]*3)]:
            with self.assertRaises(ValueError):
                splits(days, bounds)
        for bounds in [[], [(F(1), F(0))], [(F(2), F(1))], [(1, 2)]]:
            with self.assertRaises(ValueError):
                maximum_overlap(bounds)

    def test_minimum_against_exhaustive_search(self):
        from scale_breaks import minimum_multipliers
        from itertools import combinations, combinations_with_replacement
        grid = tuple(map(F, range(1, 5)))
        intervals = list(combinations_with_replacement(grid, 2))
        for sample in combinations_with_replacement(intervals, 4):
            points, proof = minimum_multipliers(reversed(sample))
            def covers(xs):
                return all(any(a <= x <= b for x in xs) for a, b in sample)
            self.assertTrue(covers(points))
            self.assertFalse(any(covers(xs) for xs in combinations(grid, len(points)-1)))
            self.assertTrue(all(a[1] < b[0] for a, b in zip(proof, proof[1:])))
            self.assertEqual(points, tuple(b for a, b in proof))

    def test_minimum_empty(self):
        from scale_breaks import minimum_multipliers
        with self.assertRaises(ValueError):
            minimum_multipliers([])
