from dataclasses import replace
from fractions import Fraction as F
import unittest
if __package__:
    from .notice_history import CashNotice, Filing, disclosed_before
else:
    from notice_history import CashNotice, Filing, disclosed_before

A = CashNotice('SZSE', '002516', '2026-11-18', '2026-11-25', F('0.0198386'), 'a'*64)
B = replace(A, announced='2026-11-20', cash=F('0.0198296'), pdf_sha256='b'*64)
HISTORY = (Filing(B, A.pdf_sha256), Filing(A))


class FilingTests(unittest.TestCase):
    def test_cutoff_does_not_backdate(self):
        self.assertEqual(disclosed_before('2026-11-18', HISTORY), ())
        self.assertEqual(disclosed_before('2026-11-19', HISTORY), (A,))
        self.assertEqual(disclosed_before('2026-11-20', HISTORY), (A,))
        self.assertEqual(disclosed_before('2026-11-25', HISTORY), (B,))

    def test_incomplete_history_and_conflicts(self):
        for history in [(HISTORY[0],), (Filing(A), Filing(B)),
                        (Filing(A), Filing(replace(B, code='000001'), A.pdf_sha256)),
                        (Filing(A), Filing(replace(B, announced=A.announced), A.pdf_sha256)),
                        (Filing(A), Filing(replace(B, announced=B.effective), A.pdf_sha256)),
                        (*HISTORY, Filing(replace(B, announced='2026-11-21', pdf_sha256='c'*64), A.pdf_sha256))]:
            with self.subTest(history=history), self.assertRaises(ValueError):
                disclosed_before('2026-11-26', history)

    def test_future_conflict_not_visible(self):
        self.assertEqual(disclosed_before('2026-11-19', [Filing(A), Filing(B)]), (A,))
