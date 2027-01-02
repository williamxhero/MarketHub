from dataclasses import replace
from fractions import Fraction as F
from pathlib import Path
import sys
import unittest

if __package__:
    from . import edition_replay as er
else:
    import edition_replay as er

A, B, C = DAYS = ('2026-11-18', '2026-11-19', '2026-11-20')
K = ('SHSE', '600000')
L = ('SZSE', '000001')
Q = er.Quote(F(10), F(10))
BOOK = {A: {K: Q, L: Q}, B: {K: Q}, C: {K: Q, L: Q}}
FACTORS = {d: {k: F(1) for k in q} for d, q in BOOK.items()}


def sample(factors=FACTORS, quotes=BOOK, pin='a'*64, half=F(1, 20000)):
    return er.prepare(DAYS, quotes, factors, basis='trial', target=B, half_unit=half, source_pin=pin)


class EditionTests(unittest.TestCase):
    def test_identity_binds_all_fields(self):
        versions = [sample(), sample(pin='b'*64), sample(half=F(1, 2000000)),
                    sample(quotes={**BOOK, B: {K: er.Quote(F(10), F(11))}}),
                    sample(factors={**FACTORS, B: {K: F(2)}})]
        self.assertEqual(len({x.snapshot.pin for x in versions}), 5)

    def test_reject_partial_or_out_of_scope(self):
        for changes in [dict(factors={**FACTORS, B: {}}), dict(factors={**FACTORS, B: {K: 1.0}}),
                        dict(quotes={**BOOK, B: {('BJSE', '920000'): Q}}),
                        dict(quotes={**BOOK, B: {K: er.Quote(F(10), F(0))}}),
                        dict(factors={A: FACTORS[A], C: FACTORS[C]}), dict(half=F(0)),
                        dict(pin='')]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                sample(**changes)

    @unittest.skipUnless(sys.platform == 'linux' and Path('/usr/lib/postgresql/18/bin/initdb').exists(),
                         'private PostgreSQL 18 required')
    def test_read_only_selected_version(self):
        first = sample()
        second = sample(factors={**FACTORS, B: {K: F(2)}})
        with er.rehearsal.private_database() as db:
            for e in (first, second):
                er.rehearsal.stage(db, e.snapshot)
            result = er.replay(db, second, second.snapshot.pin, DAYS, BOOK)
            self.assertEqual(result['returns'], {(B, *K): 1, (C, *K): F(-1, 2)})
            self.assertEqual(result['runs'], 3)
            self.assertEqual(len(result['failures']), 1)
            self.assertFalse(result['source_admission'])
            for edition, pin, panel in [
                (first, second.snapshot.pin, BOOK),
                (replace(first, half_unit=F(1, 100)), first.snapshot.pin, BOOK),
                (first, first.snapshot.pin, {**BOOK, B: {K: er.Quote(F(9), F(10))}}),
            ]:
                with self.assertRaises(ValueError):
                    er.replay(db, edition, pin, DAYS, panel)
            db.execute('DELETE FROM pg_temp.factors WHERE pin=%s AND day=%s', (second.snapshot.pin, B))
            with self.assertRaisesRegex(ValueError, 'readback'):
                er.replay(db, second, second.snapshot.pin, DAYS, BOOK)
            clean = er.replay(db, first, first.snapshot.pin, DAYS, BOOK)
            self.assertEqual(clean['failures'], [])
            self.assertEqual(set(clean['returns'].values()), {0})

    @unittest.skipUnless(sys.platform == 'linux' and Path('/usr/lib/postgresql/18/bin/initdb').exists(),
                         'private PostgreSQL 18 required')
    def test_identical_results_for_reordered_panel(self):
        quotes = {d: {K: Q, L: Q} for d in DAYS}
        factors = {d: {K: F(2 if d == B else 1), L: F(3 if d == B else 1)} for d in DAYS}
        reverse = {d: dict(reversed(list(q.items()))) for d, q in quotes.items()}
        e = sample(factors, quotes)
        self.assertEqual(e, sample(factors, reverse))
        with er.rehearsal.private_database() as db:
            er.rehearsal.stage(db, e.snapshot)
            first, second = (er.replay(db, e, e.snapshot.pin, DAYS, q) for q in (quotes, reverse))
            self.assertEqual(len(first['failures']), 2)
            self.assertEqual(first['failures'], second['failures'])
            self.assertEqual(list(first['returns'].items()), list(second['returns'].items()))
