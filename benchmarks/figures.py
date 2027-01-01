"""The arithmetic of the kill benchmark: what to expect, how sure a rate is, and if they fit."""

import itertools
import math
from bisect import bisect_left
from collections.abc import Sequence

Z_95 = 1.959963984540054


def expected_without_checkpoints(expected_kills: float, clean_run: int) -> float:
    """The chance that a job finishes if every kill sends it back to the start, with a budget of
    twice a clean run.

    With q as the chance that one request survives, it takes n survivals in a row. They can come at
    once, or right after a kill at any of the first n requests, because a later one leaves too few.
    """
    n, q = clean_run, 1 - expected_kills / clean_run
    return q**n * (1 + n * (1 - q))


def wilson(successes: int, trials: int, z: float = Z_95) -> tuple[float, float]:
    """A confidence interval for a rate that also holds near 0 and 1."""
    if not trials:
        return 0.0, 1.0
    rate = successes / trials
    spread = z * math.sqrt(rate * (1 - rate) / trials + z**2 / (4 * trials**2))
    middle, size = rate + z**2 / (2 * trials), 1 + z**2 / trials
    return max(0.0, (middle - spread) / size), min(1.0, (middle + spread) / size)


def fit_p_value(counts: Sequence[tuple[int, int, float]]) -> float:
    """One test for all rates together: how often would counts be at least this far from what is
    expected, if the expectation were right? Each of ``counts`` is successes, trials, expected rate.

    The distance is Pearson's chi-squared. Its usual table is only good for large counts, so this
    adds up the exact chances instead.
    """
    one_by_one = [_distances(trials, rate) for _, trials, rate in counts]
    seen = sum(_distance(successes, trials, rate) for successes, trials, rate in counts)
    half = len(one_by_one) // 2
    left, right = _sums(one_by_one[:half]), sorted(_sums(one_by_one[half:]))
    distances = [distance for distance, _ in right]
    chances = [chance for _, chance in reversed(right)]
    tails = list(itertools.accumulate(chances, initial=0.0))[::-1]  # of everything from there on
    slack = 1e-9 * max(1.0, seen)  # so that rounding doesn't drop the counts that were seen
    return min(
        1.0,
        math.fsum(
            chance * tails[bisect_left(distances, seen - distance - slack)]
            for distance, chance in left
        ),
    )


def _distance(successes: int, trials: int, rate: float) -> float:
    return (successes - trials * rate) ** 2 / (trials * rate * (1 - rate))


def _distances(trials: int, rate: float) -> list[tuple[float, float]]:
    """Every possible count, as its distance and its chance."""
    return [
        (_distance(k, trials, rate), math.comb(trials, k) * rate**k * (1 - rate) ** (trials - k))
        for k in range(trials + 1)
    ]


def _sums(parts: Sequence[Sequence[tuple[float, float]]]) -> list[tuple[float, float]]:
    sums = [(0.0, 1.0)]
    for part in parts:
        sums = [(d + e, p * q) for d, p in sums for e, q in part]
    return sums
