from datetime import date
from dataclasses import replace
from itertools import product
import unittest

from register_bounds import Register, bounds


class RegisterTests(unittest.TestCase):
    day = date(2026, 11, 19)
    def reg(self, pairs):
        return Register("300963.SZ", self.day, tuple(pairs), frozenset({"A"}))

    def setUp(self):
        self.rows = tuple((str(i), 3) for i in range(9))
        self.total = self.reg((("lead", 5),) + self.rows)
        self.free = self.reg(self.rows + (("other", 2),))

    def run_bounds(self, **kw):
        args = dict(symbol="300963.SZ", day=self.day, issued=100, circulating=97,
                    total=self.total, unrestricted=self.free, ordinary_a_only=True)
        return bounds(**(args | kw))

    def test_rank_and_restricted_shares(self):
        self.assertEqual(self.run_bounds(), (95, 95))
        self.assertEqual(self.run_bounds(circulating=90), (88, 90))
        with self.assertRaises(ValueError):
            self.run_bounds(circulating=98)

    def test_integer_threshold(self):
        self.assertEqual(self.run_bounds(issued=101), (97, 97))
        self.assertEqual(self.run_bounds(unrestricted=self.total), (92, 92))

    def test_bounds_against_exhaustive_allocations(self):
        # Two missing accounts, only one above the threshold.
        total = self.reg((("lead", 6), ("minor", 4)) + self.rows[:8])
        for circ in range(90, 101):
            possible = [circ - a for a,b in product(range(3), repeat=2)
                        if 0 <= circ - 29 - a - b <= 100 - 34 - 5]
            if possible:
                self.assertEqual(self.run_bounds(total=total, circulating=circ),
                                 (min(possible), max(possible)))
            else:
                with self.assertRaises(ValueError):
                    self.run_bounds(total=total, circulating=circ)

    def test_classes_are_checked_even_when_external_flag_says_a_only(self):
        for classes in (frozenset(), frozenset({"A", "H"}), frozenset({"B"}), {"A"}):
            for label, register in (("total", self.total), ("unrestricted", self.free)):
                with self.subTest(classes=classes, label=label), self.assertRaises(ValueError):
                    self.run_bounds(**{label: replace(register, classes=classes)})

    def test_reject(self):
        for changes in [
            dict(ordinary_a_only=False), dict(issued=True), dict(circulating=101),
            dict(symbol="920001.BJ"), dict(total=replace(self.total, symbol="300001.SZ")),
            dict(unrestricted=replace(self.free, day=date(2026, 9, 30))),
            dict(total=self.reg(self.rows)), dict(total=self.reg(self.rows + (("0", 3),))),
            dict(total=self.reg(self.rows + (("last", 4),))),
            dict(total=self.reg((("lead", 5),) + tuple((k, 5) for k,_ in self.rows))),
            dict(unrestricted=self.reg((("other", 4),) + self.rows)),
            dict(unrestricted=self.reg((("lead", 6),) + self.rows)),
            dict(unrestricted=self.reg(self.rows + (("tail", True),))),
        ]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.run_bounds(**changes)
