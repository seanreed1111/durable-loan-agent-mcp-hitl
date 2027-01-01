"""The draws of the kill benchmark: the same for a seed, and as likely as the protocol says."""

from collections import Counter

import pytest

from benchmarks.kill_points import WRITES, KillPoint, RandomKills, Where, draw
from benchmarks.protocol import BUDGET, CLEAN_RUN, EXPECTED_KILLS, SEEDS

PROPOSE, READ = "mcp__loanbook__propose_changes", "mcp__filings__read_section"


def _draw(rate: float, seed: int) -> list[KillPoint]:
    return list(draw(rate, seed, clean_run=CLEAN_RUN, budget=BUDGET))


def test_a_seed_always_gives_the_same_kills() -> None:
    """These numbers mustn't change, or nobody could run the published benchmark again."""
    assert _draw(4, 1) == _draw(4, 1)
    assert [(p.request, round(p.place, 4)) for p in _draw(2, 1)] == FIRST_OF_TWO
    assert _draw(2, 1) != _draw(2, 2)


def test_each_rate_has_draws_of_its_own() -> None:
    """With shared ones, the kills at a low rate would all be among those at a higher one, and the
    four results would rise and fall together."""
    for seed in range(1, 20):
        low = {p.request for p in _draw(1, seed)}
        high = {p.request for p in _draw(4, seed)}
        if low - high:
            return
    pytest.fail("every kill at the low rate is one at the high rate too")


@pytest.mark.parametrize("rate", EXPECTED_KILLS)
def test_there_are_as_many_kills_as_the_rate_says(rate: float) -> None:
    many = range(1, 4001)
    in_a_clean_run = [sum(p.request <= CLEAN_RUN for p in _draw(rate, seed)) for seed in many]
    assert sum(in_a_clean_run) / len(many) == pytest.approx(rate, rel=0.05)
    requests = Counter(p.request for seed in many for p in _draw(rate, seed))
    assert set(requests) <= set(range(1, BUDGET + 1))
    first_half = sum(count for request, count in requests.items() if request <= CLEAN_RUN)
    assert first_half / requests.total() == pytest.approx(0.5, rel=0.05)


def test_each_place_is_as_likely_as_the_others() -> None:
    points = [p for seed in range(1, 2001) for p in _draw(4, seed)]
    for tool, places in ((None, 1), (READ, 2), (PROPOSE, 3)):
        found = Counter(p.where(tool) for p in points)
        assert len(found) == places
        for count in found.values():
            assert count / len(points) == pytest.approx(1 / places, rel=0.05)


def test_only_a_write_can_be_cut_off_from_its_answer() -> None:
    for place in (0.0, 0.34, 0.5, 0.67, 0.999999):
        point = KillPoint(1, place)
        assert point.where(None) is Where.AT_THE_REQUEST
        assert point.where(READ) is not Where.AFTER_THE_WRITE
    assert {KillPoint(1, 0.99).where(tool) for tool in WRITES} == {Where.AFTER_THE_WRITE}


def test_a_plan_gives_each_kill_at_its_request() -> None:
    plan = RandomKills(4, 1, clean_run=CLEAN_RUN, budget=BUDGET)
    found = [plan.at(request) for request in range(1, BUDGET + 1)]
    assert [point for point in found if point] == _draw(4, 1)
    assert len(SEEDS) == 100


FIRST_OF_TWO = [(54, 0.3807), (99, 0.7641)]
