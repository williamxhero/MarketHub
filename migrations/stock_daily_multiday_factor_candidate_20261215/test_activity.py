import unittest
from dataclasses import replace
from decimal import Decimal

if __package__:
    from .activity import Observation, compare_activity
    from .intervals import MarketCalendars
else:
    from activity import Observation, compare_activity
    from intervals import MarketCalendars

A, B, C = DAYS = ('2001-05-10', '2001-05-11', '2001-05-14')
CAL = MarketCalendars({'SHSE': DAYS, 'SZSE': DAYS})
X = Observation('SHSE', '600721', A, None, None, None)
Y = replace(X, day=B, volume=401600, close=Decimal('11.83'), previous=Decimal('11.83'))
Z = replace(X, day=C, volume=0)
T = replace(Y, close=Decimal('11.60'))


def run_check(rows=(X, Y, Z), tape=(T,)):
    return compare_activity(CAL, 'SHSE', '600721', A, C, rows, tape)


class ActivityTests(unittest.TestCase):
    def test_special_transfer_keeps_both_prices(self):
        review = run_check()
        self.assertEqual((review.blank, review.positive, review.zero), ((A,), (B,), (C,)))
        self.assertEqual(review.differences, ((Y, T),))

    def test_decimal_scale_and_order(self):
        self.assertEqual(run_check((Z, X, Y), [replace(Y, close=Decimal('11.8300'))]).differences, ())

    def test_volume_and_previous_differences(self):
        for other in (replace(Y, volume=1), replace(Y, previous=Decimal('2'))):
            self.assertEqual(run_check(tape=[other]).differences, ((Y, other),))

    def test_duplicates_missing_and_wrong_dates(self):
        for rows, tape in (((X, Y), [Y]), ((X, X, Y, Z), [Y]), ((X, Y, Z), [Y, Y]),
                           ((X, Y, Z), []), ((X, Y, Z), [replace(Y, day=C)])):
            with self.assertRaises(ValueError):
                run_check(rows, tape)

    def test_bad_observations(self):
        for bad in (X, Z, replace(Y, market='SZSE'), replace(Y, code='600759'),
                    replace(Y, day='2001-05-12'), replace(Y, volume=True),
                    replace(Y, volume=-1), replace(Y, close=1.2),
                    replace(Y, previous=None), replace(Y, close=Decimal('NaN'))):
            with self.assertRaises(ValueError):
                run_check(tape=[bad])
