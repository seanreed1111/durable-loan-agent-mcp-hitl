"""What a job should come to, by its kills alone. The real jobs are held against it."""

import pytest

from benchmarks.fictional_loan import read_loan_script
from benchmarks.kill_points import KillPoint, NoKills, RandomKills, TheseKills, Where
from benchmarks.prediction import calls_of, predict
from benchmarks.protocol import BUDGET, CLEAN_RUN, EXPECTED_KILLS

SCRIPT = read_loan_script()
# The first filing takes this many requests. The 10th proposes, the 11th submits, the 12th finishes.
LAST_OF_FIRST = 13


def _requests(*points: KillPoint, skips_checkpoints: bool = False) -> int:
    return predict(
        SCRIPT, TheseKills(*points), BUDGET, skips_checkpoints=skips_checkpoints
    ).requests


@pytest.mark.parametrize("skips", [False, True])
def test_without_a_kill_both_arms_take_a_clean_run(skips: bool) -> None:
    job = predict(SCRIPT, NoKills(), BUDGET, skips_checkpoints=skips)
    assert (job.requests, job.kills, job.is_completed) == (CLEAN_RUN, (), True)
    assert len(calls_of(SCRIPT)[0]) == LAST_OF_FIRST


@pytest.mark.parametrize(
    ("request_number", "place", "requests"),
    [
        (1, 0.0, CLEAN_RUN + 1),
        (10, 0.99, CLEAN_RUN + 10),  # proposed but not submitted: the filing is done again
        (11, 0.5, CLEAN_RUN + 11),
        (11, 0.99, CLEAN_RUN - 2),  # submitted: nobody finishes it or says so any more
        (12, 0.0, CLEAN_RUN - 1),
        (LAST_OF_FIRST, 0.0, CLEAN_RUN),
        (CLEAN_RUN, 0.0, CLEAN_RUN),
    ],
)
def test_with_checkpoints_a_kill_costs_at_most_one_filing(
    request_number: int, place: float, requests: int
) -> None:
    kill = KillPoint(request_number, place)
    assert _requests(kill) == requests
    assert _requests(kill, skips_checkpoints=True) == request_number + CLEAN_RUN


def test_a_job_over_its_budget_isnt_finished() -> None:
    kills = TheseKills(KillPoint(50, 0.0), KillPoint(113, 0.0))
    without = predict(SCRIPT, kills, BUDGET, skips_checkpoints=True)
    assert (without.requests, without.is_completed) == (BUDGET, False)
    assert [(request, where) for request, where, _ in without.kills] == [
        (50, Where.AT_THE_REQUEST),
        (113, Where.AT_THE_REQUEST),
    ]
    assert predict(SCRIPT, kills, BUDGET, skips_checkpoints=False).is_completed


@pytest.mark.parametrize("rate", EXPECTED_KILLS)
def test_without_checkpoints_it_is_a_clean_run_in_a_row(rate: float) -> None:
    """The long way round: a job ends at the first request with a whole clean run behind it."""
    for seed in range(1_000_001, 1_000_201):
        plan = RandomKills(rate, seed, clean_run=CLEAN_RUN, budget=BUDGET)
        in_a_row, ends_at = 0, None
        for request in range(1, BUDGET + 1):
            in_a_row = 0 if plan.at(request) else in_a_row + 1
            if in_a_row == CLEAN_RUN:
                ends_at = request
                break
        job = predict(SCRIPT, plan, BUDGET, skips_checkpoints=True)
        assert (job.requests, job.is_completed) == (ends_at or BUDGET, ends_at is not None)
