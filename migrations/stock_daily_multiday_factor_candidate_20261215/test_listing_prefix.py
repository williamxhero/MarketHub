from fractions import Fraction as F
import unittest
if __package__:
    from .history import Life
    from .listing_prefix import inspect_prefix
else:
    from history import Life
    from listing_prefix import inspect_prefix

D = ("2021-12-24", "2021-12-27", "2021-12-28")
L = Life("SHSE", "603230", D[0])
R = {d: tuple(map(F, row)) for d, row in zip(D, ((10,12,9,11,8), (11,14,10,13,11), (13,15,11,14,13)))}
A = {d: tuple(x / 2 for x in row) for d, row in R.items()}


def check(raw=R, forward=A, exchange=R, day=D[1], life=L, factors=(F(1,2), F(1))):
    return inspect_prefix(D, life, day, factors, raw, forward, R, exchange)


class PrefixTests(unittest.TestCase):
    def test_no_backfill_even_if_constant_scale(self):
        r = check()
        self.assertEqual(r['missing_source_dates'], D[:1])
        self.assertEqual(r['series']['forward']['prefix_scaled'], [D[0]])
        self.assertFalse(r['series']['forward']['ratio_breaks'])

    def test_transition_and_unit_scale(self):
        r = check(forward={**A, D[0]: R[D[0]]})
        self.assertEqual(r['series']['forward']['ratio_breaks'], [D[1]])
        self.assertEqual(r['series']['backward']['ratio_breaks'], [])
        self.assertEqual(r['series']['backward']['prefix_equal_raw'], [D[0]])
        self.assertFalse(r['exchange_reference_changes'])

    def test_field_difference_and_mixed_scale(self):
        q = {**A, D[0]: A[D[0]][:4] + (F(8),), D[2]: A[D[2]][:4] + (F(7),)}
        r = check(forward=q, exchange={**R, D[1]: R[D[1]][:4] + (F(10),)})
        self.assertEqual(r['series']['forward']['prefix_other'], [D[0]])
        self.assertEqual(r['series']['forward']['event_or_later_differences'], [D[2]])
        self.assertEqual(r['exchange_differences'], [(D[1], 4)])
        self.assertEqual(r['exchange_reference_changes'], [D[1]])

    def test_invalid_scope(self):
        for kwargs in [dict(life=Life('SHSE','603230','2021-12-23')),
                       dict(life=Life('SHSE','603230',D[0],D[2])),
                       dict(day=D[0]), dict(day=D[2]), dict(day='2021-12-26'),
                       dict(exchange={}), dict(forward={**A,'2021-12-29': A[D[1]]})]:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                check(**kwargs)

    def test_bad_prices(self):
        for row in [(F(1),)*4, (F(1),)*4+(0.1,), (F(0),)*5, tuple(map(F,(1,1,2,1,1)))]:
            with self.assertRaises(ValueError):
                check(raw={**R, D[0]: row})
        with self.assertRaises(ValueError):
            check(factors=(F(1), F(0)))
