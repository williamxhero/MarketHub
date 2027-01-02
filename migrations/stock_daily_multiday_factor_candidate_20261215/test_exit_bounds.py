import unittest
from dataclasses import replace

if __package__:
    from .intervals import Life, MarketCalendars
    from .exit_bounds import ExitBound, check_exits
else:
    from intervals import Life, MarketCalendars
    from exit_bounds import ExitBound, check_exits

A, B, C, D, E, F = DAYS = tuple(f"2024-01-0{i}" for i in (2, 3, 4, 5, 8, 9))
CAL = MarketCalendars({"SZSE": DAYS, "SHSE": DAYS[:4] + (F,)})
LIFE = Life("SZSE", "000001", A, F)
ROWS = [(A, A, 1, "P"), (B, B, 1, "unreviewed"),
        (C, C, 1, "P"), (D, D, 1, "P"), (E, E, 1, "unreviewed")]
RESTORE = ExitBound(LIFE, A, B, "restoration")
RECEIPT = ExitBound(LIFE, C, E, "receipt")


class ExitChecks(unittest.TestCase):
    def test_split_rows_and_exclusive_tail(self):
        for kind in ("receipt", "decision", "publication"):
            result = check_exits(CAL, LIFE, ROWS, [RESTORE, replace(RECEIPT, basis=kind)])
            self.assertEqual(result, (0, 1))

    def test_receipt_on_delisting_day_preserves_basis(self):
        for kind in ("receipt", "decision", "delisting"):
            end = replace(RECEIPT, stop=F, basis=kind)
            self.assertEqual(check_exits(CAL, LIFE, ROWS[:2]+[(C,E,3,"P")],
                                         [RESTORE, end]), (0, 0))

    def test_no_inferred_restoration(self):
        for basis in ("resumed_trading", "positive_volume", "delisting"):
            with self.assertRaises(ValueError):
                check_exits(CAL, LIFE, ROWS, [RESTORE, replace(RECEIPT, basis=basis)])

    def test_requires_complete_exact_pairing(self):
        for group in ([RESTORE], [RECEIPT, RESTORE], [RESTORE, RECEIPT, RECEIPT],
                      [replace(RESTORE, basis="decision"), RECEIPT],
                      [RESTORE, replace(RECEIPT, start=D)],
                      [RESTORE, replace(RECEIPT, stop=F)],
                      [RESTORE, replace(RECEIPT, life=replace(LIFE, listed=B))]):
            with self.assertRaises(ValueError):
                check_exits(CAL, LIFE, ROWS, group)

    def test_identity_and_market_sessions(self):
        for life in (replace(LIFE, delisted=None), replace(LIFE, delisted="2024-01-10")):
            with self.assertRaises(ValueError):
                check_exits(CAL, life, [(A,D,4,"P"),(E,F,2,"unreviewed")],
                            [ExitBound(life, A, E, "receipt")])
        sh = Life("SHSE", "600001", A, F)
        self.assertEqual(check_exits(CAL, sh, [(A,C,3,"P"),(D,D,1,"unreviewed")],
                                     [ExitBound(sh, A, D, "decision")]), (1,))

    def test_invalid_rows_and_uncovered_issuer(self):
        self.assertEqual(check_exits(CAL, LIFE, [(A,E,5,"unreviewed")], []), ())
        for rows in (ROWS[:-1], ROWS[1:], [(A,E,5,"L")], [(A,E,5,"P")],
                     ROWS[:2]+[(C,E,3,"P")]):
            with self.assertRaises(ValueError):
                check_exits(CAL, LIFE, rows, [RESTORE, RECEIPT])

    def test_two_adjacent_episodes_not_one(self):
        with self.assertRaises(ValueError):
            check_exits(CAL, LIFE, [(A,E,5,"P")], [RESTORE, replace(RECEIPT, start=B, stop=F)])

    def test_weekend_delisting_does_not_allow_following_monday(self):
        life = replace(LIFE, delisted="2024-01-06")
        rows = [(A,C,3,"P"),(D,D,1,"unreviewed")]
        self.assertEqual(check_exits(CAL, life, rows, [ExitBound(life,A,D,"publication")]), (1,))
        with self.assertRaises(ValueError):
            check_exits(CAL, life, [(A,D,4,"P")], [ExitBound(life,A,E,"receipt")])
    def test_identity_must_match_even_for_reused_code(self):
        old = Life("SZSE", LIFE.code, A, C)
        with self.assertRaises(ValueError):
            check_exits(CAL, old, [(A,A,1,"P"),(B,B,1,"unreviewed")], [RESTORE])

    def test_unknown_basis_and_bad_coverage(self):
        for rows in ([(A,E,4,"unreviewed")], [(A,E,5,"unreviewed",1)],
                     [(A,A,1,"unreviewed"),(C,E,3,"unreviewed")]):
            with self.assertRaises(ValueError):
                check_exits(CAL, LIFE, rows, [])

    def test_later_delisting_does_not_turn_restoration_into_a_cutoff(self):
        self.assertEqual(check_exits(CAL, LIFE, [(A,A,1,"P"),(B,E,4,"unreviewed")],
                                     [RESTORE]), (0,))
