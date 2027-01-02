import unittest
from fractions import Fraction as F
if __package__:
    from .free_window import reachable_at_target
    from .boundaries import Boundary
else:
    from free_window import reachable_at_target
    from boundaries import Boundary

D = tuple(f'2026-11-{i}' for i in range(16, 21))
A, B, C, E, Z = D
EDGES = {B: (F(12), F(10)), C: (F(7), F(9)), E: (F(8), F(6)), Z: (F(11), F(13))}


class FreeWindowTests(unittest.TestCase):
    def test_both_directions_match_repeated_single_edges(self):
        out = reachable_at_target(D, C, EDGES, {A: F(2), Z: F(3)})
        for day, value, path in [(A, F(2), [(12, 10), (7, 9)]),
                                 (Z, F(3), [(13, 11), (6, 8)])]:
            lo = hi = value
            for a, b in path:
                lo = Boundary(F(a), lo, F(b), F(1)).allowed()[0]
                hi = Boundary(F(a), hi, F(b), F(1)).allowed()[1]
            self.assertEqual(out[day], (lo, hi))

    def test_no_jump_over_missing_quote(self):
        out = reachable_at_target(D, C, {**EDGES, C: None}, {A: F(2), B: F(3), Z: F(1)})
        self.assertEqual(set(out), {Z})

    def test_zero_floor(self):
        out = reachable_at_target(D, C, EDGES, {A: F(6, 100000)})
        self.assertEqual(out[A][0], 0)
        self.assertGreater(out[A][1], 0)

    def test_reject_invalid(self):
        for days, target, edges, factors in [
            (D, C, EDGES, {C: F(1)}), (D, A, EDGES, {}), (D, C, {}, {}),
            (D[::-1], C, EDGES, {}), (D, C, EDGES, {Z: 1.0}),
            (D, C, {**EDGES, B: (F(0), F(3))}, {}),
        ]:
            with self.assertRaises(ValueError):
                reachable_at_target(days, target, edges, factors)

if __package__:
    from .free_window import grid_at_target
else:
    from free_window import grid_at_target


class TickTests(unittest.TestCase):
    def test_each_edge_against_exhaustive_ticks(self):
        for start in (1, 4, 13, 32):
            for day, path in [(A, [(12, 10), (7, 9)]), (Z, [(13, 11), (6, 8)])]:
                ticks = {start}
                for a, b in path:
                    possible = set()
                    for x in ticks:
                        for y in range(1, 100):
                            if ((200*a-1)*(2*x-1) <= (200*b+1)*(2*y+1)
                                    and (200*b-1)*(2*y-1) <= (200*a+1)*(2*x+1)):
                                possible.add(y)
                    ticks = possible
                result = grid_at_target(D, C, EDGES, {day: F(start, 10000)})[day]
                self.assertEqual(ticks, set(range(result[0], result[1]+1)))

    def test_no_positive_tick(self):
        edges = {**EDGES, C: (F(1), F(100))}
        self.assertIsNone(grid_at_target(D, C, edges, {B: F(1, 10000)})[B])

    def test_off_grid(self):
        with self.assertRaises(ValueError):
            grid_at_target(D, C, EDGES, {B: F(11, 100000)})
