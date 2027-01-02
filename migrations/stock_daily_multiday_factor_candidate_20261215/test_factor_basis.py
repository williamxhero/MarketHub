from fractions import Fraction as F
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("factor_basis", Path(__file__).with_name("factor_basis.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
screen = module.screen_basis
A = ("issuer1", "2000-01-07", F(2), F(2))
B = ("issuer1", "2000-01-10", F(2), F(4))
C = ("issuer1", "2000-01-11", F(2), F(6))


class BasisTests(unittest.TestCase):
    def test_closed_contact(self):
        result = screen([A, B], F(0), F(1))
        self.assertTrue(result["compatible"])
        self.assertEqual(result["lower"], F(3, 2))
        self.assertEqual(result["upper"], F(3, 2))

    def test_global_only_failure(self):
        result = screen([A, B, C], F(0), F(1))
        self.assertFalse(result["compatible"])
        self.assertEqual(result["adjacent_breaks"], [])
        self.assertEqual((result["lower_day"], result["upper_day"]), (C[1], A[1]))

    def test_both_uncertain(self):
        result = screen([A, C], F(1, 2), F(1, 4))
        self.assertEqual(result["lower"], F(23, 10))
        self.assertEqual(result["upper"], F(3, 2))
        self.assertEqual(result["adjacent_breaks"], [(A[1], C[1])])

    def test_invalid(self):
        for rows in ([], [A], [B, A], [A, A], [A, ("issuer2", *B[1:])],
                     [A, ("issuer1", "20000110", *B[2:])],
                     [A, (*B[:2], F(1), F(3))], [A, (*B[:3], F(0))],
                     [A, (*B[:3], 4.0)]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                screen(rows, F(1), F(1))
        for half in (F(-1), 0.5, True):
            with self.assertRaises(ValueError):
                screen([A, B], half, F(0))
