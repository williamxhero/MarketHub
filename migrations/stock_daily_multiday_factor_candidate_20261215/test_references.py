import unittest
from fractions import Fraction as F
if __package__:
    from .references import compare_references
    from .history import Life
else:
    from references import compare_references
    from history import Life

D = ('2003-04-09', '2003-04-10', '2003-04-11')
L = Life('SHSE', '600018', D[0], '2006-10-20')
Q = {D[0]: (F('20.38'), F(19)), D[1]: (F('10.53'), F('9.99'))}


class ReferenceTests(unittest.TestCase):
    def test_dividend_and_split(self):
        edge, = compare_references(D, L, Q, {D[1]: (F('0.40'), F(2))})
        self.assertEqual((edge.expected, edge.outcome), (F('9.99'), 'action_match'))

    def test_missed_dividend(self):
        q = {**Q, D[1]: (F('10.53'), F('20.38'))}
        edge, = compare_references(D, L, q, {D[1]: (F('0.40'), F(2))})
        self.assertEqual(edge.outcome, 'action_difference')

    def test_no_ex_reference_keeps_gap(self):
        q = {D[0]: Q[D[0]], D[2]: Q[D[1]]}
        edge, = compare_references(D, L, q, {D[2]: None})
        self.assertEqual((edge.outcome, edge.expected, edge.missing_sessions),
                         ('no_ex_reference', None, (D[1],)))

    def test_repeated_reference_is_not_a_split(self):
        q = {**Q, D[1]: (F(18), F(19))}
        edge, = compare_references(D, L, q, {})
        self.assertTrue(edge.repeated_prior_reference)
        self.assertEqual(edge.outcome, 'unexplained')

    def test_ambiguous_action_date_rejected(self):
        for day in (D[0], D[2]):
            with self.assertRaises(ValueError):
                compare_references(D, L, Q, {day: None})

    def test_identity_and_unobserved_days(self):
        for days, q in [(D + ('2006-10-26',), Q), (D, {}), (D[:1], Q)]:
            with self.assertRaises(ValueError):
                compare_references(days, L, q, {})

    def test_invalid_inputs(self):
        for terms in [(0.4, F(2)), (F(-1), F(2)), (F(21), F(2)), (F(0), F(0))]:
            with self.assertRaises(ValueError):
                compare_references(D, L, Q, {D[1]: terms})
        with self.assertRaises(ValueError):
            compare_references(D, L, {D[0]: (F(0), F(2))}, {})
