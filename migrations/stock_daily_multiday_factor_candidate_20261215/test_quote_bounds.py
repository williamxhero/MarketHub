import unittest
from fractions import Fraction as F

if __package__:
    from .quote_bounds import check_quote
else:
    from quote_bounds import check_quote


def check(market="SHSE", code="600721", day="2001-05-11", **changes):
    args = dict(ohlc=(F("11.60"),) * 4, shares=401600, amount=F(4658560),
                amount_half=F(1, 2), reference=F("11.83"), change=F("-0.23"))
    return check_quote(market, code, day, **(args | changes))


class QuoteTests(unittest.TestCase):
    def test_one_price(self):
        result = check()
        self.assertTrue(result.single_price and result.amount_compatible)
        self.assertTrue(result.reference_matches)

    def test_stale_flat_quote(self):
        result = check(ohlc=(F("11.83"),) * 4, change=F(0))
        self.assertEqual(result.amount_gap, F("92367.5"))
        self.assertFalse(result.amount_compatible)

    def test_closed_boundaries(self):
        for sign in (-1, 1):
            self.assertTrue(check(amount=F(4658560)+sign*F(1,2)).amount_compatible)
            self.assertEqual(check(amount=F(4658560)+sign*F(51,100)).amount_gap, F(1,100))

    def test_range_is_not_close(self):
        result = check(ohlc=tuple(map(F, (10, 13, 9, 12))))
        self.assertTrue(result.amount_compatible)
        self.assertFalse(result.single_price or result.reference_matches)
        self.assertEqual(result.implied_reference, F("12.23"))

    def test_identity(self):
        for args in (("BJSE","920001"), ("SHSE","000001"), ("SZSE","000001","2001-02-29")):
            with self.assertRaises(ValueError):
                check(*args)

    def test_malformed(self):
        for args in (dict(shares=True), dict(shares=0), dict(amount=1.0),
                     dict(amount_half=F(-1)), dict(amount=F(0)),
                     dict(ohlc=(F(2),)*3), dict(ohlc=(F(1),F(2),F(1),F(3))),
                     dict(reference=F(0)), dict(change=F(12)), dict(change=False)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                check(**args)
