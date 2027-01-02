import unittest
from fractions import Fraction as F
if __package__:
    from .action_reference import OrdinaryTerms, action_reference
else:
    from action_reference import OrdinaryTerms, action_reference


class ActionTests(unittest.TestCase):
    def test_rights_and_bonus(self):
        self.assertEqual(action_reference(F('10.04'), ordinary=OrdinaryTerms(
            rights=F('0.2'), rights_price=F('9.5'))), F('9.95'))
        self.assertEqual(action_reference(F('11.67'), ordinary=OrdinaryTerms(
            cash=F('.02'), bonus=F('.23'))), F('9.47'))

    def test_round_only_once(self):
        terms = OrdinaryTerms(F('.0335'), F('.3'))
        self.assertEqual(action_reference(F('11.31'), ordinary=terms), F('8.67'))
        self.assertEqual(action_reference(F(2), ordinary=OrdinaryTerms(F('.005'))), F(2))

    def test_override_is_separate(self):
        self.assertEqual(action_reference(F('2.87'), disclosed=F('2.58')), F('2.58'))
        with self.assertRaises(ValueError):
            action_reference(F('2.87'), ordinary=OrdinaryTerms(bonus=F('.9')), disclosed=F('2.58'))

    def test_reject_invalid(self):
        for terms in (None, OrdinaryTerms(), OrdinaryTerms(F(-1)), OrdinaryTerms(F(2)),
                      OrdinaryTerms(rights=F(1)), OrdinaryTerms(rights_price=F(2)),
                      OrdinaryTerms(bonus=0.1)):
            with self.subTest(terms=terms), self.assertRaises(ValueError):
                action_reference(F(2), ordinary=terms)
        for value in (0.2, F(0), F(-1)):
            with self.assertRaises(ValueError):
                action_reference(F(2), disclosed=value)
