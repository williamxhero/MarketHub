from fractions import Fraction as F
import unittest
if __package__:
    from .identity import Life, partition, corroborate
else:
    from identity import Life, partition, corroborate

D = ('2006-10-19', '2006-10-20', '2006-10-23', '2006-10-24', '2006-10-25', '2006-10-26')
K = ('SHSE','600018')
OLD = Life(*K, '2000-07-19', D[1])
NEW = Life(*K, D[5])


class PartitionTests(unittest.TestCase):
    def test_reused_code_keeps_vacancy_and_both_identities(self):
        self.assertEqual(partition(D, [OLD, NEW]), [(0,1,OLD), (1,5,None), (5,6,NEW)])

    def test_instant_switch_is_not_a_gap(self):
        after = Life(*K, D[1])
        self.assertEqual(partition(D, [OLD, after]), [(0,1,OLD), (1,6,after)])

    def test_reject_ambiguous_lineage(self):
        for seq in ([OLD, OLD], [NEW, OLD], [OLD, Life('SZSE','000004',D[-1])],
                    [Life(*K,D[0]), NEW], [Life(*K,D[1],D[1])], []):
            with self.assertRaises(ValueError):
                partition(D, seq)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.raw = {d:(F(5),F(10)) for d in D}
        self.adj = {d:(F(1),F(2)) for d in D}

    def check(self, date='2006-10-18', days=D):
        return corroborate(days, Life(*K,'2006-10-17'), date, F(1,5), self.raw, self.adj)

    def test_constant_event_supported_by_both_prices(self):
        self.assertEqual(self.check(), F(1,5))

    def test_missing_price_cannot_support_a_whole_interval(self):
        self.raw.pop(D[1])
        with self.assertRaises(ValueError):
            self.check()

    def test_conflicting_close_or_previous_close(self):
        for pair in [(F(1),F(3)), (F(2),F(2)), (1.,2.), (F(0),F(0))]:
            self.adj[D[2]]=pair
            with self.assertRaises(ValueError):
                self.check()

    def test_no_pre_listing_or_future_seed(self):
        for date in ('2006-10-16',D[1]):
            with self.assertRaises(ValueError):
                self.check(date)
