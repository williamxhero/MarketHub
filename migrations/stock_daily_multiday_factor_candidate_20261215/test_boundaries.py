import unittest
from fractions import Fraction as F

if __package__:
    from .boundaries import Boundary, screen_boundaries
else:
    from boundaries import Boundary, screen_boundaries


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        self.edge = Boundary(F(10), F(1), F(10), F(1))

    def test_one_scale_for_both_ends(self):
        right = Boundary(F(10), F(2), F(10), F(2))
        result = screen_boundaries(self.edge, right)
        self.assertLess(F(result["lower"]), 1)
        self.assertGreater(F(result["upper"]), 1)
        self.assertEqual(result["status"], "compatible")
        self.assertEqual(screen_boundaries(self.edge, Boundary(F(10), F(2), F(10), F(1)))["status"], "disjoint")

    def test_touching_bounds(self):
        lo, hi = self.edge.allowed()
        right = Boundary(F(10), F(1), F(10), lo/hi)
        result = screen_boundaries(self.edge, right)
        self.assertEqual(result["status"], "compatible")
        self.assertEqual(result["lower"], result["upper"])

    def test_invert_quote_and_factor_rounding(self):
        lo, hi = Boundary(F(20), F(3), F(10), F(2)).allowed()
        p, h = F(1, 200), F(1, 20000)
        self.assertEqual((lo*2+h)*(10+p), (20-p)*(3-h))
        self.assertEqual((hi*2-h)*(10-p), (20+p)*(3+h))

    def test_missing(self):
        for pair in [(None, None), (self.edge, None), (None, self.edge)]:
            self.assertEqual(screen_boundaries(*pair)["status"], "missing")

    def test_invalid_present_even_if_other_side_missing(self):
        for bad in (0.1, F(0), F(-1)):
            with self.assertRaises(ValueError):
                screen_boundaries(None, Boundary(F(1), F(1), F(1), bad))
