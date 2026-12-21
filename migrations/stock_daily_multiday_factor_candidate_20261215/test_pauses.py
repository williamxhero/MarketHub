import unittest
if __package__:
    from .intervals import Life, MarketCalendars
    from .pauses import Pause, split_pauses, add_pauses
else:
    from intervals import Life, MarketCalendars
    from pauses import Pause, split_pauses, add_pauses

A, B, C, D, E = DAYS = ('2021-07-15','2021-07-16','2021-07-19','2021-07-20','2021-07-21')
CAL = MarketCalendars({'SHSE': DAYS, 'SZSE': DAYS})
LIFE = Life('SZSE', '000001', A, E)
ROWS = [(A,B,2),(C,D,2)]


class Pauses(unittest.TestCase):
    def test_cutoff_preserves_source_splits(self):
        result = split_pauses(CAL, LIFE, ROWS, [Pause(B,D,'decision_cutoff')])
        self.assertEqual(result, [(0,A,A,1,'unreviewed'),(0,B,B,1,'P'),
                                  (1,C,C,1,'P'),(1,D,D,1,'unreviewed')])

    def test_multiple_episodes(self):
        result = split_pauses(CAL, LIFE, [(A,D,4)], [Pause(A,B,'restoration'),Pause(C,E,'delisting')])
        self.assertEqual(result, [(0,A,A,1,'P'),(0,B,B,1,'unreviewed'),(0,C,D,2,'P')])

    def test_bad_boundaries(self):
        for pauses in ([Pause(A,C,'restoration'),Pause(B,D,'decision_cutoff')],
                       [Pause(A,B,'zero_volume')], [Pause(A,E,'restoration')],
                       [Pause(B,D,'delisting')], [Pause(B,'2021-07-17','restoration')],
                       [Pause(B,B,'restoration')], [Pause(D,'2021-07-22','decision_cutoff')]):
            with self.assertRaises(ValueError):
                split_pauses(CAL, LIFE, ROWS, pauses)

    def test_bad_intervals(self):
        for rows in (ROWS[:1], ROWS[1:], [(A,B,3)], [(A,E,5)], [(A,A,True)], ROWS[::-1]):
            with self.assertRaises(ValueError):
                split_pauses(CAL, LIFE, rows, [])

    def test_restoration_precedes_trading_resumption(self):
        # Selected observations around the 000520 boundaries, not a full calendar.
        before, start, last, restored, still_halted, traded = dates = (
            '2014-05-15', '2014-05-16', '2015-08-17',
            '2015-08-18', '2015-12-17', '2015-12-18')
        calendars = MarketCalendars({'SHSE': dates, 'SZSE': dates})
        result = split_pauses(calendars, Life('SZSE', '000520', before),
                              [(before, last, 3), (restored, traded, 3)],
                              [Pause(start, restored, 'restoration')])
        self.assertEqual(result, [(0, before, before, 1, 'unreviewed'),
                                  (0, start, last, 2, 'P'),
                                  (1, restored, traded, 3, 'unreviewed')])

    def test_earlier_episode_preserves_later_pause(self):
        rows = [(A, C, 3, 'unreviewed'), (D, D, 1, 'P')]
        self.assertEqual(add_pauses(CAL, LIFE, rows, [Pause(A, B, 'restoration')]),
                         [(0, A, A, 1, 'P'), (0, B, C, 2, 'unreviewed'), (1, D, D, 1, 'P')])

    def test_duplicate_and_partial_evidence_overlap_fail(self):
        rows = [(A, B, 2, 'unreviewed'), (C, D, 2, 'P')]
        for start in (B, C):
            with self.assertRaises(ValueError):
                add_pauses(CAL, LIFE, rows, [Pause(start, E, 'delisting')])
        with self.assertRaises(ValueError):
            add_pauses(CAL, LIFE, [(A, D, 4, 'L')], [])
