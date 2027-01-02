import unittest
from dataclasses import replace
from fractions import Fraction as F

if __package__:
    from .action_prefix import CashNotice, Quote, replay_days
else:
    from action_prefix import CashNotice, Quote, replay_days

A, B, C = DAYS = ('2026-11-18', '2026-11-19', '2026-11-20')
K = ('SHSE', '600000')
L = ('SZSE', '000001')
Q = Quote(F(10), F(10))
BOOK = {A: {K: Q, L: Q}, B: {K: Quote(F(9), F(10))}, C: {K: Q, L: Q}}
NOTICE = CashNotice(*K, A, B, F(1), 'a'*64)


class PrefixTests(unittest.TestCase):
    def test_prefix_and_gap(self):
        rows = dict(replay_days(DAYS, BOOK, [NOTICE]))
        self.assertEqual(rows[B][K], (A, F(10, 9)))
        self.assertEqual(rows[C][L], (C, F(1)))
        self.assertEqual(rows[C][K], (A, F(10, 9)))
        earlier = dict(replay_days((A, B), {A: BOOK[A], B: BOOK[B]}, [NOTICE]))
        self.assertEqual(rows[B], earlier[B])

    def test_never_derive_from_reference(self):
        for notices in [[], [NOTICE, NOTICE], [replace(NOTICE, cash=F(2))],
                        [replace(NOTICE, announced=B)], [replace(NOTICE, announced=C)],
                        [replace(NOTICE, pdf_sha256='')], [replace(NOTICE, cash=1.0)],
                        [replace(NOTICE, market='BJSE', code='920000')],
                        [NOTICE, CashNotice(*L, B, C, F(1), 'b'*64)]]:
            with self.subTest(notices=notices), self.assertRaises(ValueError):
                list(replay_days(DAYS, BOOK, notices))

    def test_late_failure_preserves_prefix(self):
        it = replay_days(DAYS, {**BOOK, C: {K: Quote(F(9), F(10))}}, [NOTICE])
        self.assertEqual(next(it)[0], A)
        self.assertEqual(next(it)[1][K], (A, F(10, 9)))
        with self.assertRaisesRegex(ValueError, 'unexplained reference'):
            next(it)

    def test_sub_cent_cash_keeps_unchanged_step(self):
        days = (A, B)
        values = dict(replay_days(days, {A: {K: Q}, B: {K: Q}}, [replace(NOTICE, cash=F(1, 1000))]))
        self.assertEqual(values[B][K], (A, F(1)))
