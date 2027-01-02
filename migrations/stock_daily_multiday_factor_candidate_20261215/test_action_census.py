from fractions import Fraction as F
import unittest

if __package__:
    from .action_census import reconcile
else:
    from action_census import reconcile

A, B = '2026-11-18', '2026-11-19'
K, L, M = ('SHSE', '600000'), ('SZSE', '000001'), ('SZSE', '000002')
Q = (True, F(10), F(10))
BOOK = {A: {K: Q, L: Q, M: Q},
        B: {K: (True, F(9), F(9)), L: Q, M: (False, F(10), F(10))}}


class CensusTests(unittest.TestCase):
    def check(self, sh, sz):
        return reconcile([A, B], BOOK, {'source': {(B, 'SHSE'): sh, (B, 'SZSE'): sz}})['registers']['source']

    def test_symmetric_cases(self):
        r = self.check([], ['000001', '000002', '000003'])
        self.assertEqual(r['unchanged'], [(B, *L)])
        self.assertEqual(r['without_pair'], [(B, *M)])
        self.assertEqual(r['outside_roster'], [(B, 'SZSE', '000003')])
        self.assertEqual(r['change_unlisted'], [(B, *K)])

    def test_missing_not_a_negative(self):
        r = self.check(None, None)
        self.assertEqual(r['change_uncovered'], [(B, *K)])
        self.assertEqual(r['zero_uncovered'], [(B, *M)])
        self.assertFalse(r['change_unlisted'])

    def test_no_cross_gap(self):
        previous = {**BOOK[A], K: (False, F(10), F(0))}
        r = reconcile([A, B], {A: previous, B: BOOK[B]},
                      {'src': {(B, 'SHSE'): ['600000'], (B, 'SZSE'): []}})
        self.assertFalse(r['changes'])
        self.assertEqual(r['registers']['src']['without_pair'], [(B, *K)])

    def test_bad_scope(self):
        for codes in (['600000', '600000'], ['920000'], ['000001']):
            with self.assertRaises(ValueError):
                self.check(codes, [])
        with self.assertRaises(ValueError):
            reconcile([A, B], BOOK, {'src': {(B, 'SHSE'): []}})
