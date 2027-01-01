"""The arithmetic of the kill benchmark, held against counting and against known values."""

import math
import random

import pytest

from benchmarks.figures import expected_without_checkpoints, fit_p_value, wilson
from benchmarks.kill_points import draw
from benchmarks.protocol import BUDGET, CLEAN_RUN, EXPECTED_KILLS


def finishes_without_checkpoints(kills: set[int], clean_run: int, budget: int) -> bool:
    """What the formula stands for, step by step."""
    in_a_row = 0
    for request in range(1, budget + 1):
        in_a_row = 0 if request in kills else in_a_row + 1
        if in_a_row == clean_run:
            return True
    return False


@pytest.mark.parametrize("rate", EXPECTED_KILLS)
def test_the_formula_is_what_the_rules_come_to(rate: float) -> None:
    """With the benchmark's own draws, for seeds that it doesn't use."""
    seeds = range(1_000_001, 1_010_001)
    finished = sum(
        finishes_without_checkpoints(
            {p.request for p in draw(rate, seed, clean_run=CLEAN_RUN, budget=BUDGET)},
            CLEAN_RUN,
            BUDGET,
        )
        for seed in seeds
    )
    expected = expected_without_checkpoints(rate, CLEAN_RUN)
    error = math.sqrt(expected * (1 - expected) / len(seeds))
    assert finished / len(seeds) == pytest.approx(expected, abs=4 * error)


def test_the_formula_for_a_run_so_short_that_it_can_be_counted_by_hand() -> None:
    """Two requests, four in the budget, each survives half the time: SS, KSS, and SKSS or KKSS."""
    assert expected_without_checkpoints(1, 2) == pytest.approx(1 / 4 + 1 / 8 + 2 / 16)


@pytest.mark.parametrize(
    ("successes", "trials", "low", "high"),
    [  # Newcombe 1998, table I, method 3: the score interval without continuity correction
        (81, 263, 0.2553, 0.3662),
        (15, 148, 0.0624, 0.1605),
        (0, 20, 0.0, 0.1611),
        (1, 29, 0.0061, 0.1718),
    ],
)
def test_the_interval_is_wilsons(successes: int, trials: int, low: float, high: float) -> None:
    assert wilson(successes, trials) == pytest.approx((low, high), abs=5e-5)


def test_the_interval_stays_between_nothing_and_everything() -> None:
    assert 1 - 1e-12 < wilson(100, 100)[1] <= 1
    assert 0 <= wilson(0, 100)[0] < 1e-12
    assert wilson(0, 0) == (0.0, 1.0)


def test_counts_as_expected_fit_and_counts_far_off_dont() -> None:
    rates = [expected_without_checkpoints(rate, CLEAN_RUN) for rate in EXPECTED_KILLS]
    close = [(round(100 * rate), 100, rate) for rate in rates]
    assert fit_p_value(close) > 0.99
    worse = [(successes - 15, trials, rate) for successes, trials, rate in close[:2]] + close[2:]
    assert fit_p_value(worse) < 1e-4


def test_the_p_value_of_one_small_count_is_the_sum_by_hand() -> None:
    """Of 4 fair coins, 0 or 4 heads are at least as far from 2 as 4 heads."""
    assert fit_p_value([(4, 4, 0.5)]) == pytest.approx(2 / 16)
    assert fit_p_value([(2, 4, 0.5)]) == pytest.approx(1)


def test_a_right_benchmark_is_rejected_about_once_in_a_hundred() -> None:
    rates = [expected_without_checkpoints(rate, CLEAN_RUN) for rate in EXPECTED_KILLS]
    dice = random.Random("a right benchmark")
    rejected, times = 0, 400
    for _ in range(times):
        counts = [(sum(dice.random() < p for _ in range(100)), 100, p) for p in rates]
        rejected += fit_p_value(counts) < 0.01
    assert rejected <= 12  # 4 are expected
