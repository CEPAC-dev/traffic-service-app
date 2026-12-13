"""RIRO estimate (ported from the MATLAB script) and the three-leg estimate on the MATLAB example."""
import unittest

from trafficlens.services import turning_movement as tm
from trafficlens.services import turning_movement_riro as riro
from trafficlens.services.turning_movement import TurningMovementError

# A matrix that satisfies every RIRO rule; the counts below are derived from it, so a feasible answer exists.
KNOWN = [[20, 100, 300, 30], [25, 10, 80, 15], [250, 22, 12, 90], [70, 18, 8, 5]]
RATINGS = [[1, 2, 3, 1], [2, 1, 3, 2], [3, 1, 1, 2], [3, 2, 1, 1]]
INFLOWS = [sum(row) for row in KNOWN]
OUTFLOWS = [sum(KNOWN[i][j] for i in range(4)) for j in range(4)]
U_TURNS = [60, 10, 90, 5]


def total(matrix, cells):
    return sum(matrix[i][j] for i, j in cells)


class RiroEstimateTests(unittest.TestCase):
    def setUp(self):
        self.result = riro.estimate_riro(INFLOWS, OUTFLOWS, RATINGS, U_TURNS)
        self.matrix = self.result.matrix

    def test_rows_and_columns_match_the_counts(self):
        for i in range(4):
            self.assertAlmostEqual(sum(self.matrix[i]), INFLOWS[i], places=6)
        for j in range(4):
            self.assertAlmostEqual(sum(self.matrix[i][j] for i in range(4)), OUTFLOWS[j], places=6)

    def test_u_turn_totals_hold(self):
        self.assertAlmostEqual(total(self.matrix, riro.GROUP_1), 60, places=6)
        self.assertAlmostEqual(self.matrix[1][1], 10, places=6)
        self.assertAlmostEqual(total(self.matrix, riro.GROUP_3), 90, places=6)
        self.assertAlmostEqual(self.matrix[3][3], 5, places=6)

    def test_lower_rating_never_above_higher_rating(self):
        for e in range(4):
            for i in range(4):
                for j in range(4):
                    if 0 < RATINGS[e][i] < RATINGS[e][j]:
                        self.assertLessEqual(self.matrix[e][i], self.matrix[e][j] + 1e-7)

    def test_no_negative_counts_and_rounded_rows_add_up(self):
        self.assertTrue(all(v >= -1e-9 for row in self.matrix for v in row))
        for i in range(4):
            self.assertEqual(sum(self.result.rounded[i]), INFLOWS[i])

    def test_same_counts_give_the_same_answer(self):
        again = riro.estimate_riro(INFLOWS, OUTFLOWS, RATINGS, U_TURNS)
        self.assertEqual(again.matrix, self.result.matrix)
        self.assertEqual(again.cell_std, self.result.cell_std)

    def test_pinned_movements_have_no_spread_and_the_rest_do(self):
        self.assertAlmostEqual(self.result.cell_std[1][1], 0, places=9)
        self.assertAlmostEqual(self.result.cell_std[3][3], 0, places=9)
        self.assertGreater(self.result.cell_std[0][2], 0)
        self.assertEqual(self.result.samples_used, riro.SAMPLES)

    def test_to_dict_is_json_friendly(self):
        import json
        data = json.loads(json.dumps(self.result.to_dict()))
        self.assertEqual(data["method"], "riro")
        self.assertEqual(data["u_turns"], U_TURNS)
        self.assertEqual(len(data["cell_std"]), 4)

    def test_a_movement_rated_zero_carries_nothing(self):
        ratings = [row[:] for row in RATINGS]
        ratings[0][1] = 0                        # leg 1 to leg 2 not allowed
        counts = [row[:] for row in KNOWN]
        moved = counts[0][1]
        counts[0][1] = 0
        counts[0][2] += moved
        result = riro.estimate_riro([sum(r) for r in counts], [sum(counts[i][j] for i in range(4)) for j in range(4)],
                                    ratings, U_TURNS)
        self.assertEqual(result.matrix[0][1], 0)
        self.assertEqual(result.rounded[0][1], 0)

    def test_unbalanced_totals_are_scaled_and_flagged(self):
        result = riro.estimate_riro([v * 1.3 for v in INFLOWS], OUTFLOWS, RATINGS, [v * 1.15 for v in U_TURNS])
        self.assertTrue(result.balanced_by_scaling)
        self.assertTrue(any("scaled" in w for w in result.warnings))
        self.assertAlmostEqual(sum(sum(r) for r in result.matrix), sum(result.outflows), places=5)

    def test_second_u_turn_group_may_exceed_the_first(self):
        """The MATLAB script capped both groups at U_Turns(1); here every group is bounded by its own total."""
        known = [[40, 100, 300, 60], [50, 10, 80, 30], [250, 2, 1, 90], [70, 2, 1, 5]]
        ins, outs = [sum(r) for r in known], [sum(known[i][j] for i in range(4)) for j in range(4)]
        u = [total(known, riro.GROUP_1), 10, total(known, riro.GROUP_3), 5]
        self.assertLess(4 * u[0], u[2])           # capping group 3 at U_Turns(1) would make this infeasible
        result = riro.estimate_riro(ins, outs, [[2] * 4 for _ in range(4)], u)
        self.assertAlmostEqual(total(result.matrix, riro.GROUP_3), u[2], places=6)

    def test_impossible_counts_explain_themselves(self):
        with self.assertRaises(TurningMovementError) as caught:
            riro.estimate_riro(INFLOWS, OUTFLOWS, RATINGS, [500, 10, 90, 5])
        self.assertIn("No estimate fits", str(caught.exception))
        zero = [row[:] for row in RATINGS]
        zero[1][1] = 0                           # U-turn total 2 needs 2->2, which is now not allowed
        with self.assertRaises(TurningMovementError):
            riro.estimate_riro(INFLOWS, OUTFLOWS, zero, U_TURNS)

    def test_bad_input(self):
        for args in (([1, 2, 3], OUTFLOWS, RATINGS, U_TURNS), (INFLOWS, OUTFLOWS, RATINGS, [1, 2, 3]),
                     (INFLOWS, OUTFLOWS, [[1] * 3] * 4, U_TURNS), (INFLOWS, OUTFLOWS, [[4] * 4] * 4, U_TURNS),
                     ([-1, 2, 3, 4], OUTFLOWS, RATINGS, U_TURNS), ([0] * 4, [0] * 4, RATINGS, U_TURNS)):
            with self.subTest(args=args), self.assertRaises(TurningMovementError):
                riro.estimate_riro(*args)


class ThreeLegMatlabExampleTests(unittest.TestCase):
    """The example at the top of threeLeg.m (legs S, E, W): the same method gives the same whole vehicles."""

    def test_matches_the_matlab_iterative_scaling(self):
        result = tm.estimate_turning_movements([949, 0, 386], [938, 161, 0], [[3, 0, 0], [1, 1, 1], [2, 2, 0]],
                                               legs=("S", "E", "W"))
        self.assertEqual(result.rounded, ((865, 0, 0), (0, 0, 0), (174, 178, 0)))
        self.assertTrue(result.balanced_by_scaling)

    def test_ratings_decide_the_order(self):
        result = tm.estimate_turning_movements([500, 400, 300], [450, 450, 300], [[0, 1, 3], [3, 0, 1], [1, 3, 0]])
        for i, row in enumerate(result.rounded):
            self.assertEqual(sum(row), (500, 400, 300)[i])
        self.assertGreater(result.rounded[0][2], result.rounded[0][1])
        self.assertGreater(result.rounded[1][0], result.rounded[1][2])
        self.assertGreater(result.rounded[2][1], result.rounded[2][0])


if __name__ == "__main__":
    unittest.main()
