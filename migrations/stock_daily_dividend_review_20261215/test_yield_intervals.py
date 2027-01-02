"""Offline tests for two reported dividend yields on the same symbol and day."""
import unittest
from datetime import date
from decimal import Decimal as D, localcontext
from fractions import Fraction as F
from dataclasses import replace
from yield_intervals import Observation, compare, implied_cash


class IntervalTests(unittest.TestCase):
    def setUp(self):
        self.x = Observation('600461.SH', date(2026, 11, 19), D('1.00'), D('10000'), 2, 'half_up')
        self.y = replace(self.x, percent=D('1.004999'), places=6, display='truncate')

    def test_endpoints(self):
        span = implied_cash(self.x)
        self.assertEqual((span.low, span.high), (F(199, 2), F(201, 2)))
        self.assertTrue(span.contains(F(199, 2)))
        self.assertFalse(span.contains(F(201, 2)))
        self.assertEqual(compare(self.x, self.y).status, 'overlap')
        self.assertEqual(compare(self.x, replace(self.y, percent=D('1.005'))).status, 'disjoint')

    def test_zero_and_missing(self):
        self.assertEqual(implied_cash(replace(self.x, percent=D('0'))).low, 0)
        self.assertIsNone(implied_cash(replace(self.y, percent=None)))
        self.assertEqual(compare(self.x, replace(self.y, percent=None)).status, 'missing')
        self.assertIsNone(compare(self.x, replace(self.y, percent=None)).intersection)

    def test_unequal_bases(self):
        z = replace(self.y, basis=D('5000'), percent=D('2'))
        self.assertEqual(compare(self.x, z), compare(z, self.x))
        self.assertTrue(compare(self.x, z).intersection.contains(F(100)))
        self.assertEqual(compare(self.x, replace(self.y, basis=D('20000'))).status, 'disjoint')

    def test_inputs(self):
        for changes in [dict(places=True),dict(places=-1),dict(places=10),dict(percent=D('1.001')),
                        dict(percent=D('-0.01')),dict(percent=D('NaN')),dict(basis=D('Infinity')),
                        dict(basis=1.0),dict(basis=D('0')),dict(display='auto'),dict(day=None),
                        dict(symbol='689009.SH'),dict(symbol='920641.BJ'),dict(symbol='600461.SZ')]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                implied_cash(replace(self.x, **changes))

    def test_mismatched_keys_rejected_even_if_missing(self):
        for change in [dict(symbol='600462.SH'),dict(day=date(2026,11,18))]:
            with self.assertRaises(ValueError):
                compare(self.x, replace(self.y, percent=None, **change))

    def test_real_counterexample(self):
        a = replace(self.x, percent=D('4.82'), basis=D('12431268231.60'))
        b = replace(self.y, percent=D('4.824135'), basis=D('12517298295.36'))
        with localcontext() as ctx:
            ctx.prec=4
            self.assertEqual(compare(a,b).status,'disjoint')
            self.assertTrue(compare(a,replace(b,basis=a.basis)).intersection.contains(F('599701231.20')))

class BasisTests(unittest.TestCase):
    def test_exact_product_under_small_context(self):
        from yield_intervals import market_value
        with localcontext() as ctx:
            ctx.prec = 5
            self.assertEqual(market_value(D('45.50'), D('634713543.0')), D('28879466206.50'))

    def test_invalid_bases(self):
        from yield_intervals import market_value
        for price, shares in [(D('0'),D('1')), (D('5'), D('0.5')), (D('5'),D('-1')),
                              (D('NaN'), D('3')), (D('1'), D('Infinity')), (1.0,D('100'))]:
            with self.assertRaises(ValueError):
                market_value(price,shares)
