import unittest
from fractions import Fraction as F
if __package__:
    from .display_bounds import feasible_shares, display_contains
else:
    from display_bounds import feasible_shares, display_contains


class DisplayTests(unittest.TestCase):
    def test_truncated_shares(self):
        for n in (100, 151, 199):
            self.assertTrue(display_contains(F(n), F(100), F(100), "floor"))
        for n in (99, 200):
            self.assertFalse(display_contains(F(n), F(100), F(100), "floor"))

    def test_half_up_ties(self):
        self.assertTrue(display_contains(F(50), F(100), F(100), "half_up"))
        self.assertFalse(display_contains(F(150), F(100), F(100), "half_up"))

    def test_reject_missing_or_unit_mismatch(self):
        for args in [(None,F(0),F(1),"floor"), (True,F(1),F(1),"half_up"),
                     (F(0),F(0),F(0),"floor"), (F(-1),F(0),F(1),"floor"),
                     (F(1),F(1),F(100),"floor"), (F(1),F(1),F(1),"other")]:
            with self.assertRaises(ValueError):
                display_contains(*args)

    def test_zero_display_does_not_imply_no_trade(self):
        self.assertEqual(feasible_shares(F(1),F(2),F(0),F(0),F(100),F(100),"floor"), (0,99))

    def test_open_upper_amount_boundary(self):
        self.assertEqual(feasible_shares(F(2),F(2),F(100),F(300),F(100),F(100),"floor"), (150,199))
        self.assertIsNone(feasible_shares(F(2),F(2),F(100),F(400),F(100),F(100),"floor"))

    def test_price_range(self):
        self.assertEqual(feasible_shares(F(2),F(3),F(100),F(400),F(100),F(100),"floor"), (134,199))

    def test_bad_band(self):
        for lo,hi in [(F(0),F(1)),(F(2),F(1)),(1.0,F(2))]:
            with self.assertRaises(ValueError):
                feasible_shares(lo,hi,F(0),F(0),F(1),F(1),"floor")

    def test_brute_force_small_grid(self):
        for mode in ("half_up","floor"):
            for lo,hi in [(F(1,3),F(2,3)), (F(3,2),F(3,2)), (F(1),F(4))]:
                for shares in range(0,12,3):
                    for amount in range(0,32,4):
                        actual = feasible_shares(lo,hi,F(shares),F(amount),F(3),F(4),mode)
                        offset = F(1,2) if mode=="half_up" else F(0)
                        values = [n for n in range(16) if int(F(n,3)+offset)*3==shares
                                  and int(n*lo/4+offset)*4<=amount<=int(n*hi/4+offset)*4]
                        self.assertEqual(actual, (min(values), max(values)) if values else None)
