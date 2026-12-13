"""Turning-movement estimate for a right-in / right-out (RIRO) intersection.

Ported from TM_Estimation_RIRO_Intersection_19_4_2025.m. The intersection has four legs (row =
from leg, column = to leg, legs counter-clockwise like the four-leg service) and, besides what
enters and leaves every leg and the rating of every movement, the client gives four U-turn totals.

Every estimate must satisfy, exactly:

  * the movements of a leg add up to the leg's inflow (after inflow/outflow balancing);
  * the movements arriving at a leg add up to the leg's outflow;
  * a movement rated 0 (not allowed) carries 0 vehicles and no movement is negative;
  * within a leg a lower-rated movement never carries more than a higher-rated one;
  * the four U-turn totals, which tie these movements together (leg numbers start at 1):

        U-turn total 1 = 3->2 + 3->3 + 4->2 + 4->3
        U-turn total 2 = 2->2
        U-turn total 3 = 1->1 + 1->4 + 2->1 + 2->4
        U-turn total 4 = 4->4

Many matrices satisfy all of that. Like the MATLAB script, this module draws ``SAMPLES`` random
vertices of the feasible region (a random linear objective each time) and reports their mean as
the estimate and their standard deviation per movement as a measure of how loosely the counts
pin it down. The MATLAB script draws different random numbers on every run; here the random
generator is seeded from the inputs, so the same counts always give the same answer, which is
what a result that an administrator approves and a client downloads needs.

Differences from the MATLAB script, on purpose:

  * The script also caps every movement of the two U-turn groups at ``U_Turns(1)``. For the group
    of total 3 that is the wrong total and could make a feasible problem infeasible. The group
    equations already bound each movement by its own total, so no cap is needed and none is used.
  * An infeasible problem raises ``TurningMovementError`` with an explanation instead of writing
    "No valid solution" into a file.

Nothing here touches Flask or the database. Needs scipy.
"""
import json
import math
import statistics
import zlib
from dataclasses import dataclass

from trafficlens.services.turning_movement import (
    COLUMN_GAP_WARNING, FOUR_LEG_NAMES, IMBALANCE_WARNING, TurningMovementError,
    TurningMovementResult, _number, _round_half_up)

METHOD_RIRO = "riro"
SAMPLES = 100                      # random vertices averaged, as in the MATLAB script
LEGS = 4

# (from, to) cells, zero-based: [row][column].
GROUP_1 = ((2, 1), (2, 2), (3, 1), (3, 2))     # U-turn total 1
CELL_2 = (1, 1)                                # U-turn total 2
GROUP_3 = ((0, 0), (0, 3), (1, 0), (1, 3))     # U-turn total 3
CELL_4 = (3, 3)                                # U-turn total 4
U_TURN_CELLS = (GROUP_1, (CELL_2,), GROUP_3, (CELL_4,))

# Starting ratings of the grid: every allowed movement medium, U-turns on the diagonal low.
DEFAULT_CLASSES = tuple(tuple(1 if i == j else 2 for j in range(LEGS)) for i in range(LEGS))


@dataclass(frozen=True)
class RiroResult(TurningMovementResult):
    u_turns: tuple = ()
    cell_std: tuple = ()          # standard deviation of every movement over the sampled vertices
    samples_used: int = 0

    def to_dict(self):
        data = super().to_dict()
        data.update(u_turns=list(self.u_turns), cell_std=[list(row) for row in self.cell_std],
                    samples_used=self.samples_used)
        return data


def _validate(inflows, outflows, classes, u_turns, legs):
    if len(inflows) != LEGS or len(outflows) != LEGS:
        raise TurningMovementError("A RIRO intersection has four legs: give four inflows and four outflows.")
    if u_turns is None or len(u_turns) != LEGS:
        raise TurningMovementError("Give the four U-turn totals.")
    legs = tuple(FOUR_LEG_NAMES if legs is None else legs)
    if len(legs) != LEGS:
        raise TurningMovementError("Give one name per leg.")
    inflows = [_number(v, f"Inflow of {legs[k]}") for k, v in enumerate(inflows)]
    outflows = [_number(v, f"Outflow of {legs[k]}") for k, v in enumerate(outflows)]
    u_turns = [_number(v, f"U-turn total {k + 1}") for k, v in enumerate(u_turns)]
    if len(classes) != LEGS or any(len(row) != LEGS for row in classes):
        raise TurningMovementError("The class table must be 4 x 4.")
    for i, row in enumerate(classes):
        for j, value in enumerate(row):
            if isinstance(value, bool) or value not in (0, 1, 2, 3):
                raise TurningMovementError(f"The class of {legs[i]} to {legs[j]} must be 0, 1, 2 or 3.")
    if sum(inflows) <= 0 or sum(outflows) <= 0:
        raise TurningMovementError("Total inflow and total outflow must both be above zero.")
    return legs, inflows, outflows, [list(row) for row in classes], u_turns


def _seed(inflows, outflows, classes, u_turns):
    text = json.dumps([inflows, outflows, classes, u_turns], sort_keys=True)
    return zlib.crc32(text.encode("utf-8"))


def _problem(inflows, outflows, classes, u_turns):
    """The linear program as dense lists: equality rows, order rows (A x <= 0) and the upper bounds."""
    cell = lambda i, j: i * LEGS + j
    upper = [0.0] * (LEGS * LEGS)
    for i in range(LEGS):
        for j in range(LEGS):
            if classes[i][j] != 0:
                upper[cell(i, j)] = min(inflows[i], outflows[j])
    a_eq, b_eq = [], []

    def equation(cells, total):
        row = [0.0] * (LEGS * LEGS)
        for i, j in cells:
            row[cell(i, j)] = 1.0
        a_eq.append(row)
        b_eq.append(total)

    for i in range(LEGS):
        equation([(i, j) for j in range(LEGS)], inflows[i])
    for j in range(LEGS):
        equation([(i, j) for i in range(LEGS)], outflows[j])
    for cells, total in zip(U_TURN_CELLS, u_turns):
        equation(cells, total)

    a_ub = []
    for e in range(LEGS):
        for i in range(LEGS):
            for j in range(LEGS):
                if 0 < classes[e][i] < classes[e][j]:          # lower rating never above a higher one
                    row = [0.0] * (LEGS * LEGS)
                    row[cell(e, i)], row[cell(e, j)] = 1.0, -1.0
                    a_ub.append(row)
    return a_eq, b_eq, a_ub, upper


def _round_rows(matrix, classes, inflows):
    """Whole vehicles per movement; each row adds up to its (rounded) inflow, not-allowed cells stay 0."""
    rounded = []
    for i in range(LEGS):
        allowed = [j for j in range(LEGS) if classes[i][j] > 0]
        counts = [int(math.floor(matrix[i][j] + 1e-9)) if j in allowed else 0 for j in range(LEGS)]
        missing = _round_half_up(inflows[i]) - sum(counts)
        order = sorted(allowed, key=lambda j: -(matrix[i][j] - counts[j]))
        while missing > 0 and order:
            for j in order:
                if missing == 0:
                    break
                counts[j] += 1
                missing -= 1
        rounded.append(tuple(counts))
    return tuple(rounded)


def estimate_riro(inflows, outflows, classes, u_turns, legs=None, samples=SAMPLES):
    try:
        import numpy as np
        from scipy.optimize import linprog
    except ImportError:
        raise TurningMovementError("The RIRO estimate needs the scipy package. Run: pip install scipy") from None

    legs, inflows, outflows, classes, u_turns = _validate(inflows, outflows, classes, u_turns, legs)
    original_inflows, original_outflows = tuple(inflows), tuple(outflows)
    total_in, total_out = sum(inflows), sum(outflows)
    imbalance = abs(total_in - total_out) / max(total_in, total_out)
    scaled = abs(total_in - total_out) > 1e-6
    if scaled:
        average = (total_in + total_out) / 2
        inflows = [v * average / total_in for v in inflows]
        outflows = [v * average / total_out for v in outflows]

    a_eq, b_eq, a_ub, upper = _problem(inflows, outflows, classes, u_turns)
    bounds = [(0.0, u) for u in upper]
    rng = np.random.default_rng(_seed(list(original_inflows), list(original_outflows), classes, u_turns))
    kwargs = dict(A_eq=np.array(a_eq), b_eq=np.array(b_eq), bounds=bounds, method="highs")
    if a_ub:
        kwargs.update(A_ub=np.array(a_ub), b_ub=np.zeros(len(a_ub)))
    vertices = []
    for _ in range(max(1, int(samples))):
        solution = linprog(rng.uniform(-1.0, 1.0, LEGS * LEGS), **kwargs)
        if solution.status == 2:          # infeasible: no objective can change that, stop at once
            break
        if solution.status == 0:
            vertices.append(solution.x)
    if not vertices:
        raise TurningMovementError(
            "No estimate fits these counts. The entering and leaving totals, the four U-turn totals and the "
            "ratings cannot all hold at once. Check that every movement tied to a U-turn total is rated above 0 "
            "and that the U-turn totals are not larger than the traffic that can make them.")
    stack = np.array(vertices)
    mean = stack.mean(axis=0)
    spread = stack.std(axis=0, ddof=1) if len(vertices) > 1 else np.zeros(LEGS * LEGS)
    flow = [[float(mean[i * LEGS + j]) for j in range(LEGS)] for i in range(LEGS)]
    cell_std = tuple(tuple(float(spread[i * LEGS + j]) for j in range(LEGS)) for i in range(LEGS))

    column_gaps = tuple(sum(flow[i][j] for i in range(LEGS)) - outflows[j] for j in range(LEGS))
    warnings = []
    if imbalance > IMBALANCE_WARNING:
        warnings.append(
            f"Total inflow ({total_in:.0f}) and total outflow ({total_out:.0f}) differ by {imbalance * 100:.0f}%; "
            "both were scaled to their average, so the counts used are not the ones entered.")
    for j, gap in enumerate(column_gaps):
        if outflows[j] > 0 and abs(gap) / outflows[j] > COLUMN_GAP_WARNING:
            warnings.append(f"Arrivals at {legs[j]} are {abs(gap) / outflows[j] * 100:.0f}% off its outflow.")
    if len(vertices) < samples:
        warnings.append(f"Only {len(vertices)} of {samples} samples could be solved; the estimate is less reliable.")
    return RiroResult(
        legs=legs, original_inflows=original_inflows, original_outflows=original_outflows,
        inflows=tuple(inflows), outflows=tuple(outflows), balanced_by_scaling=scaled, imbalance=imbalance,
        matrix=tuple(tuple(row) for row in flow), rounded=_round_rows(flow, classes, inflows),
        column_gaps=column_gaps, row_std=tuple(statistics.stdev(row) for row in flow),
        warnings=tuple(warnings), method=METHOD_RIRO, cell_std=cell_std,
        u_turns=tuple(int(v) if float(v).is_integer() else v for v in u_turns),
        samples_used=len(vertices))
