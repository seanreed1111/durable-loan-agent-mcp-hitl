"""The kill benchmark on a real Postgres, with real workers that are really killed.

These jobs have seeds and kill points that never count. It needs Docker and the invented loan:

    uv run python -m benchmarks.kill_benchmark fetch-loan
    uv run pytest -m benchmark
"""

import asyncio
from collections.abc import AsyncGenerator, Sequence
from pathlib import Path

import pytest

from benchmarks import one_job
from benchmarks.databases import Databases, open_databases
from benchmarks.fictional_loan import read_answers, read_loan, read_loan_script
from benchmarks.kill_points import KillPlan, KillPoint, NoKills, RandomKills, TheseKills, Where
from benchmarks.one_job import BenchmarkFault, JobResult, Kill, Trial, run_job
from benchmarks.prediction import predict
from benchmarks.protocol import BUDGET, CLEAN_RUN, TRIAL_SEEDS
from loan_desk.agent.scripted import Script
from loan_desk.loanbook.values import MaturityValue

pytestmark = pytest.mark.benchmark
PROPOSE, SUBMIT = "mcp__loanbook__propose_changes", "mcp__loanbook__submit_change_set"
FINISH = "mcp__job__finish_filing"
TERMS, OUTLINE = "mcp__loanbook__list_term_definitions", "mcp__filings__get_outline"
AT_THE_REQUEST, IN_THE_TOOL_CALL, AFTER_THE_WRITE = 0.0, 0.5, 0.99


class Bench:
    """Runs jobs side by side, each in a folder and a database of its own."""

    def __init__(self, databases: Databases, folder: Path) -> None:
        self._databases = databases
        self._folder = folder
        self._at_once = asyncio.Semaphore(3)
        self._jobs = 0

    async def run(
        self,
        plan: KillPlan,
        *,
        skips_checkpoints: bool = False,
        budget: int = BUDGET,
        script: Script | None = None,
    ) -> JobResult:
        self._jobs += 1
        folder = self._folder / f"job-{self._jobs}"
        folder.mkdir()
        answers = read_answers(read_loan())
        trial = Trial(plan, budget, skips_checkpoints)
        async with self._at_once, self._databases.new() as settings:
            return await run_job(settings, script or read_loan_script(), answers, trial, folder)


@pytest.fixture
async def bench(tmp_path: Path) -> AsyncGenerator[Bench]:
    async with open_databases() as databases:
        yield Bench(databases, tmp_path)


def _in_short(kills: Sequence[Kill]) -> list[tuple[int, Where, str | None]]:
    return [(kill.request, kill.where, kill.tool) for kill in kills]


def _without_times(result: JobResult) -> dict[str, object]:
    return result.model_dump(
        exclude={"seconds": True, "kills": {"__all__": {"seconds_until_next_request"}}}
    )


async def test_a_job_without_a_kill_is_the_same_in_both_arms(bench: Bench) -> None:
    both = await asyncio.gather(
        *(bench.run(NoKills(), skips_checkpoints=skips) for skips in (False, True))
    )
    for result in both:
        assert result.is_completed, result
        assert (result.requests, result.kills, result.summaries) == (CLEAN_RUN, (), 0)


async def test_three_seeds_of_each_arm_end_as_their_kills_say(bench: Bench) -> None:
    """Every kill that was drawn has landed where it should, and every job took exactly the requests
    that its kills come to. With checkpoints, all of them end right."""
    plans = [RandomKills(4, seed, clean_run=CLEAN_RUN, budget=BUDGET) for seed in TRIAL_SEEDS[:3]]
    jobs = [(plan, skips) for skips in (False, True) for plan in plans]
    jobs.append(jobs[0])  # the same one again
    results = await asyncio.gather(
        *(bench.run(plan, skips_checkpoints=skips) for plan, skips in jobs)
    )
    for (plan, skips), result in zip(jobs, results, strict=True):
        expected = predict(read_loan_script(), plan, BUDGET, skips_checkpoints=skips)
        assert tuple(_in_short(result.kills)) == expected.kills
        assert result.requests == expected.requests
        assert result.is_completed == expected.is_completed, result
        assert result.ran_out_of_budget != expected.is_completed
        assert result.audit_log_is_intact
        assert result.has_no_duplicates
    for result in results[:3]:
        assert result.is_completed
        assert result.requests > CLEAN_RUN
    assert _without_times(results[0]) == _without_times(results[6])


async def test_a_kill_lands_in_every_place_that_there_is(bench: Bench) -> None:
    """A clean run proposes, submits and finishes the first filing with its requests 10 to 12, and
    says so with the 13th. The next worker begins that filing again."""
    plan = TheseKills(
        KillPoint(1, AT_THE_REQUEST),
        KillPoint(3, IN_THE_TOOL_CALL),
        KillPoint(13, AFTER_THE_WRITE),
        KillPoint(24, IN_THE_TOOL_CALL),
        KillPoint(36, IN_THE_TOOL_CALL),
    )
    result = await bench.run(plan)
    assert _in_short(result.kills) == [
        (1, Where.AT_THE_REQUEST, TERMS),
        (3, Where.IN_THE_TOOL_CALL, OUTLINE),
        (13, Where.AFTER_THE_WRITE, PROPOSE),
        (24, Where.IN_THE_TOOL_CALL, SUBMIT),
        (36, Where.IN_THE_TOOL_CALL, FINISH),
    ]
    assert result.is_completed, result


async def test_a_write_is_saved_only_if_the_kill_comes_after_it(bench: Bench) -> None:
    """Once a filing is submitted, nobody has to go through it again."""
    before, after = await asyncio.gather(
        *(
            bench.run(TheseKills(KillPoint(11, place)))
            for place in (IN_THE_TOOL_CALL, AFTER_THE_WRITE)
        )
    )
    assert (before.is_completed, after.is_completed) == (True, True)
    assert before.requests == 11 + CLEAN_RUN
    assert after.requests == CLEAN_RUN - 2  # nobody finishes it any more, or says that it is done


async def test_a_kill_at_the_very_last_request(bench: Bench) -> None:
    last = TheseKills(KillPoint(CLEAN_RUN, AT_THE_REQUEST))
    with_checkpoints, without = await asyncio.gather(
        bench.run(last), bench.run(last, skips_checkpoints=True)
    )
    assert with_checkpoints.is_completed  # all was submitted: the next worker asks for nothing
    assert with_checkpoints.requests == CLEAN_RUN
    assert with_checkpoints.kills[0].seconds_until_next_request is None
    assert without.is_completed
    assert without.requests == BUDGET  # the last one that it may


async def test_a_job_is_stopped_at_its_budget_and_isnt_finished(bench: Bench) -> None:
    short, exact = await asyncio.gather(
        bench.run(NoKills(), budget=CLEAN_RUN - 1), bench.run(NoKills(), budget=CLEAN_RUN)
    )
    assert (short.ran_out_of_budget, short.is_completed) == (True, False)
    assert short.requests == CLEAN_RUN - 1
    assert exact.is_completed


async def test_a_job_with_a_wrong_or_missing_change_isnt_finished(bench: Bench) -> None:
    """It waits for approval like any other. Only the answers show that it isn't right."""
    first, *others = read_loan_script().filings
    (line, *lines) = first.lines
    assert isinstance(line.new_value, MaturityValue)
    wrong = line.new_value.model_copy(update={"date": line.new_value.date.replace(year=2027)})
    scripts = [
        Script(filings=(first.model_copy(update={"lines": changed}), *others))
        for changed in ((line.model_copy(update={"new_value": wrong}), *lines), (*lines,))
    ]
    for result in await asyncio.gather(
        *(bench.run(NoKills(), script=script) for script in scripts)
    ):
        assert result.reached_approval
        assert not result.is_right
        assert not result.is_completed
        assert "original-agreement has other changes than the answer" in result.problems


async def test_no_worker_outlives_its_job(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """Here the benchmark stops in the moment between a kill and the next worker."""
    started: list[int] = []
    start = one_job._Bench.start_worker

    async def stop_first(self: one_job._Bench) -> None:
        if started:
            await self.stop()
        await start(self)
        assert self._worker is not None
        started.append(self._worker.pid)

    monkeypatch.setattr(one_job._Bench, "start_worker", stop_first)
    monkeypatch.setattr(one_job, "NOTHING_HAPPENED_FOR_SECONDS", 5)
    with pytest.raises(BenchmarkFault, match="Nothing has happened"):
        await bench.run(TheseKills(KillPoint(1, AT_THE_REQUEST)))
    assert len(set(started)) == 1


async def test_a_kill_that_never_lands_gives_no_result(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Here the benchmark waits for a call under a name that never comes."""
    monkeypatch.setitem(one_job._ARRIVES_AS, FINISH, "no_such_tool")
    finish = CLEAN_RUN - 1  # the last tool call
    with pytest.raises(BenchmarkFault, match=f"The kill at request {finish} never landed"):
        await bench.run(TheseKills(KillPoint(finish, 0.99)))


async def test_a_worker_that_dies_by_itself_gives_no_result(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(one_job, "NOTHING_HAPPENED_FOR_SECONDS", 8)
    monkeypatch.setattr(one_job, "_worker_arguments", lambda *_: "{}")
    with pytest.raises(BenchmarkFault, match="Nothing has happened for 8 seconds"):
        await bench.run(NoKills())
