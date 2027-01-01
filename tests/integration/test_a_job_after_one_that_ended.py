"""No change is lost between two jobs, or when a person decides while the agent is at work.

A job can be cancelled or fail at any moment. What it proposed and nobody decided on is taken back
then, so the next one has to propose it again. What a person rejected is still to be done as well,
and what is written or was rejected for good isn't.
"""

from collections.abc import AsyncGenerator, Collection
from uuid import UUID, uuid4

import pytest

from loan_desk import demo
from loan_desk.agent.job_state import DO_AGAIN, LEAVE_ALONE, render_redo
from loan_desk.agent.runner import AgentStopped
from loan_desk.agent.scripted import read_script
from loan_desk.jobs.decisions import deliver, of_ended_jobs, store
from loan_desk.jobs.filing_loop import NotFinished
from loan_desk.loanbook import rules
from loan_desk.loanbook.models import ChangeSet, Decision, DecisionResult, Refused
from loan_desk.ports import FilingTask, JobRun
from tests.integration.conftest import Desk
from tests.integration.job_support import JobDesk, open_job_desk
from tests.integration.test_decision_rules import answers
from tests.support import ALICE, BOB, LOAN, TINY_LOAN_SCRIPT

pytestmark = pytest.mark.integration

AGREEMENT, FIRST, SECOND = "credit-agreement", "amendment-1", "amendment-2"
ALL = (AGREEMENT, FIRST, SECOND)
MARGIN, LIQUIDITY = 1, 2
SCRIPT = {filing.document_id: filing for filing in read_script(TINY_LOAN_SCRIPT).filings}


@pytest.fixture
async def jobs(desk: Desk) -> AsyncGenerator[JobDesk]:
    async with open_job_desk(desk) as job_desk:
        yield job_desk


class StopsAt:
    """The usual agent, which can't go on once it gets to this filing."""

    def __init__(self, jobs: JobDesk, document_id: str) -> None:
        self._real, self._document_id = jobs.agent, document_id

    async def work_on(self, task: FilingTask, *rest: object, **options: object) -> str:
        if task.filing.document_id == self._document_id:
            raise AgentStopped("It can't go on.")
        return await self._real.work_on(task, *rest, **options)  # ty: ignore


class OneByOne:
    """Sends the script's lines one at a time, and leaves out what the loan book can't take, as the
    real agent is told to. ``also`` are terms to propose although the script wouldn't again."""

    def __init__(
        self,
        jobs: JobDesk,
        *,
        conditional: Collection[tuple[str, str]] = (),
        also: Collection[tuple[str, str]] = (),
        before: object = None,
    ) -> None:
        self._book = jobs.desk.loan_book
        self._conditional, self._also, self._before = conditional, also, before

    async def work_on(self, task: FilingTask, checkpoint, log: object, **options: object) -> str:
        run, name = task.run, task.filing.document_id
        if self._before is not None:
            await self._before(name)  # ty: ignore
        lines, facilities = SCRIPT[name].proposal(task.redo or "")
        again, _ = SCRIPT[name].proposal(DO_AGAIN)
        sent, names = 0, (run.actor, run.job_id, run.loan_id, name)
        known = {line.term_key for line in lines}
        more = [x for x in again if (name, x.term_key) in self._also and x.term_key not in known]
        for line in (*lines, *more):
            if (name, line.term_key) in self._conditional:
                line = line.model_copy(update={"effective_from": None})
            try:
                await self._book.propose_changes(*names, [line], facilities, epoch=run.epoch)
                sent += 1
            except Refused as refused:
                assert refused.code == "out_of_order"
        await self._book.submit_change_set(*names, has_no_changes=not sent, epoch=run.epoch)
        return await checkpoint.finish_filing(name)


async def decide(
    jobs: JobDesk, document_id: str, *rejected: int, met: str = "2026-08-15", reason: str = "No."
) -> None:
    change_set = await jobs.latest(document_id)
    lines = [
        {"change_id": str(line.change_id), "is_approved": False, "reject_reason": reason}
        if number in rejected
        else {
            "change_id": str(line.change_id),
            "is_approved": True,
            "effective_from": met if line.is_conditional else None,
        }
        for number, line in enumerate(change_set.lines)
    ]
    answer = await jobs.request(
        "POST",
        f"/change-sets/{change_set.change_set_id}/decision",
        person="Bob",
        json={"payload_sha256": change_set.payload_sha256, "lines": lines},
    )
    assert answer.status_code == 200, answer.text


async def run(jobs: JobDesk) -> str:
    job = await jobs.started()
    await jobs.work()
    return job


async def approve_the_rest(jobs: JobDesk, job: str):
    for name in ALL:
        latest = await jobs.latest(name)
        if latest.status == "pending" and str(latest.job_id) in job:
            await decide(jobs, name)
    await jobs.work()
    return await jobs.get(job)


async def written(jobs: JobDesk) -> int:
    return await jobs.desk.count("loanbook.term_versions")


# --- After a failed or cancelled job ----------------------------------------------------


@pytest.mark.parametrize("fails_at", [AGREEMENT, SECOND])
async def test_what_a_failed_job_had_left_to_do_is_done_by_the_next(
    jobs: JobDesk, fails_at: str
) -> None:
    """Its second try for the agreement is or isn't submitted when it fails, and amendment 2, which
    builds on that, still waits."""
    job, real = await run(jobs), jobs.agent
    await decide(jobs, AGREEMENT, LIQUIDITY)
    jobs.agent = StopsAt(jobs, fails_at)
    await jobs.work()
    assert (await jobs.get(job))["state"] == "failed"
    jobs.agent = real
    done = await approve_the_rest(jobs, await run(jobs))
    assert (done["state"], done["not_written"]) == ("succeeded", [])
    assert await written(jobs) == 8


async def test_the_next_job_can_begin_before_the_old_proposals_are_taken_back(
    jobs: JobDesk,
) -> None:
    job = await run(jobs)
    await decide(jobs, AGREEMENT, LIQUIDITY)
    await jobs.work()
    await jobs.post(f"{job}/cancel")
    following = await jobs.started()
    await jobs.worker().run(UUID(following.removeprefix("/jobs/")))  # the queue has both
    await jobs.work()
    done = await approve_the_rest(jobs, following)
    assert (done["state"], done["not_written"]) == ("succeeded", [])
    assert await written(jobs) == 8


async def test_the_third_job_isnt_told_to_do_what_the_second_got_written(jobs: JobDesk) -> None:
    job, real = await run(jobs), jobs.agent
    await decide(jobs, AGREEMENT, MARGIN, LIQUIDITY)
    await jobs.post(f"{job}/cancel")
    await jobs.work()
    jobs.agent = OneByOne(jobs, also={(AGREEMENT, "applicable_margin")})
    second = await run(jobs)
    lines = (await jobs.latest(AGREEMENT)).lines
    assert {line.term_key for line in lines} == {"applicable_margin", "minimum_liquidity"}
    margin = next(n for n, line in enumerate(lines) if line.term_key == "applicable_margin")
    await decide(jobs, AGREEMENT, margin)
    await jobs.post(f"{second}/cancel")
    await jobs.work()
    told = render_redo(
        JobRun(ALICE, uuid4(), LOAN), AGREEMENT, await jobs.desk.loan_book.get_change_sets(LOAN)
    )
    again, _, alone = str(told).partition(LEAVE_ALONE)
    assert "applicable_margin" in again
    assert "minimum_liquidity" not in again
    assert "minimum_liquidity (all): written" in alone
    jobs.agent = real
    third = await run(jobs)
    assert (await jobs.get(third))["state"] == "waiting_for_person"


async def test_a_job_reports_what_was_rejected_before_it_and_not_what_got_written(
    jobs: JobDesk,
) -> None:
    job, real = await run(jobs), jobs.agent
    await decide(jobs, AGREEMENT, LIQUIDITY)
    jobs.agent = StopsAt(jobs, AGREEMENT)
    await jobs.work()
    assert (await jobs.get(job))["state"] == "failed"
    jobs.agent = real
    following = await approve_the_rest(jobs, await run(jobs))
    assert following["not_written"] == []
    await jobs.post(f"{job}/resume")
    await jobs.work()
    resumed = await jobs.get(job)
    assert (resumed["state"], resumed["not_written"]) == ("succeeded", [])


async def test_an_agent_that_takes_its_second_try_back_loses_nothing(desk: Desk) -> None:
    await desk.run_agent()
    agreement, *_ = await desk.loan_book.get_change_sets(LOAN)
    await desk.decide(agreement, *answers(agreement, LIQUIDITY))
    run, names = JobRun(ALICE, desk.job_id, LOAN), (ALICE, desk.job_id, LOAN)
    for name in (AGREEMENT, SECOND):
        told = render_redo(run, name, await desk.loan_book.get_change_sets(LOAN))
        await desk.loan_book.propose_changes(*names, name, SCRIPT[name].proposal(str(told))[0])
        if name == AGREEMENT:
            await desk.loan_book.submit_change_set(*names, name)
    before = {(x.term_key, x.facility_id) for x in (await _latest(desk, SECOND)).lines}
    await desk.loan_book.withdraw_change_set(*names, SECOND)  # it wants to begin again
    await desk.run_agent()
    now = await _latest(desk, SECOND)
    assert {(x.term_key, x.facility_id) for x in now.lines} == before
    assert len(before) == 3


async def _latest(desk: Desk, document_id: str) -> ChangeSet:
    found = await desk.loan_book.get_change_sets(LOAN)
    return rules.latest([s for s in found if s.document_id == document_id])[0]


async def test_a_resumed_job_takes_back_what_another_has_settled(jobs: JobDesk) -> None:
    real = jobs.agent
    jobs.agent = StopsAt(jobs, SECOND)
    job = await run(jobs)
    assert (await jobs.get(job))["state"] == "failed"
    jobs.agent = real
    await jobs.desk.settle(AGREEMENT)
    await jobs.post(f"{job}/resume")
    await jobs.work()
    own = [s for s in await jobs.desk.loan_book.get_change_sets(LOAN) if str(s.job_id) in job]
    assert [(s.document_id, s.status) for s in own if s.document_id == AGREEMENT] == [
        (AGREEMENT, "withdrawn")
    ]
    assert (await approve_the_rest(jobs, job))["state"] == "succeeded"


async def test_the_agent_cant_finish_a_filing_before_it_has_done_it_again(jobs: JobDesk) -> None:
    job, real, told = await run(jobs), jobs.agent, []
    await decide(jobs, AGREEMENT, LIQUIDITY)

    class Hasty:
        async def work_on(self, task: FilingTask, checkpoint, *rest: object, **options: object):
            with pytest.raises(NotFinished) as refused:
                await checkpoint.finish_filing(task.filing.document_id)
            told.append(str(refused.value))
            return await real.work_on(task, checkpoint, *rest, **options)  # ty: ignore

    jobs.agent = Hasty()
    await jobs.work()
    assert "Part of what was proposed for credit-agreement has to be done again." in told[0]
    assert (await jobs.get(job))["waiting_for"] == ["approval"]


# --- A date that comes too late ---------------------------------------------------------

MATURITY_WAITS = {(AGREEMENT, "maturity_date")}  # as if that had been conditional
TOO_LATE = "2025-06-01"  # after amendment 1 changes it


async def test_what_comes_too_late_while_the_agent_works_is_in_the_report(jobs: JobDesk) -> None:
    """Bob says that the conditions were met on a day after the next filing's change. That change
    can't be written any more, and the agent leaves it out."""
    has_decided = False

    async def before(name: str) -> None:
        nonlocal has_decided
        if name == FIRST and not has_decided:
            has_decided = True
            await decide(jobs, AGREEMENT, met=TOO_LATE)

    jobs.agent = OneByOne(jobs, conditional=MATURITY_WAITS, before=before)
    done = await approve_the_rest(jobs, await run(jobs))
    assert done["state"] == "succeeded"
    (left_out,) = done["not_written"]
    assert (left_out["document_id"], left_out["value"]) == (FIRST, "2028-01-16")
    assert left_out["why"] == "it came too late"


async def test_what_came_too_late_in_a_job_before_is_in_the_next_ones_report(
    jobs: JobDesk,
) -> None:
    jobs.agent = OneByOne(jobs, conditional=MATURITY_WAITS)
    job = await run(jobs)
    await decide(jobs, AGREEMENT, met=TOO_LATE)
    first = (await jobs.latest(FIRST)).lines
    assert {x.term_key: x.status for x in first}["maturity_date"] == "stale"
    await jobs.post(f"{job}/cancel")
    await jobs.work()
    done = await approve_the_rest(jobs, await run(jobs))
    assert done["state"] == "succeeded"
    assert [(x["document_id"], x["value"]) for x in done["not_written"]] == [(FIRST, "2028-01-16")]


class _Drafts(OneByOne):
    """Has saved its lines for amendment 1 when Bob decides, and then submits them."""

    def __init__(self, jobs: JobDesk) -> None:
        super().__init__(jobs, conditional=MATURITY_WAITS)
        self._jobs = jobs

    async def work_on(self, task: FilingTask, checkpoint, log: object, **options: object) -> str:
        run, name = task.run, task.filing.document_id
        if name != FIRST:
            return await super().work_on(task, checkpoint, log, **options)
        names = (run.actor, run.job_id, run.loan_id, name)
        lines, _ = SCRIPT[name].proposal(task.redo or "")
        await self._book.propose_changes(*names, lines, epoch=run.epoch)
        await decide(self._jobs, AGREEMENT, met=TOO_LATE)
        submitted = await self._book.submit_change_set(*names, epoch=run.epoch)
        assert "maturity_date" not in {line.term_key for line in submitted.lines}
        return await checkpoint.finish_filing(name)


async def test_a_draft_that_came_too_late_can_still_be_sent_without_that_line(
    jobs: JobDesk,
) -> None:
    """The agent had saved the line already when Bob decided."""
    jobs.agent = _Drafts(jobs)
    done = await approve_the_rest(jobs, await run(jobs))
    assert done["state"] == "succeeded"
    assert [(x["document_id"], x["value"]) for x in done["not_written"]] == [(FIRST, "2028-01-16")]


async def test_that_line_is_reported_even_if_the_job_is_cancelled_after_that(
    jobs: JobDesk,
) -> None:
    """And Bob had rejected the other line, so the next job only has to do that one again."""
    jobs.agent = _Drafts(jobs)
    job = await run(jobs)
    assert [x.term_key for x in (await jobs.latest(FIRST)).lines] == ["applicable_margin"]
    await decide(jobs, FIRST, 0)
    await jobs.post(f"{job}/cancel")
    await jobs.work()
    jobs.agent = OneByOne(jobs, conditional=MATURITY_WAITS, also={(FIRST, "applicable_margin")})
    done = await approve_the_rest(jobs, await run(jobs))
    assert done["state"] == "succeeded"
    assert [(x["document_id"], x["value"]) for x in done["not_written"]] == [(FIRST, "2028-01-16")]


async def test_the_next_job_reports_for_one_that_was_cancelled_and_only_once(
    jobs: JobDesk,
) -> None:
    """The cancelled one had settled the filing, so the next one doesn't go through it again."""
    jobs.agent = OneByOne(jobs, conditional=MATURITY_WAITS)
    job = await run(jobs)
    await decide(jobs, AGREEMENT, met=TOO_LATE)
    await jobs.work()
    await decide(jobs, FIRST)
    await jobs.post(f"{job}/cancel")
    await jobs.work()
    done = await approve_the_rest(jobs, await run(jobs))
    assert [(x["document_id"], x["value"]) for x in done["not_written"]] == [(FIRST, "2028-01-16")]
    later = await jobs.get(await run(jobs))
    assert (later["state"], later["not_written"]) == ("succeeded", [])


# --- In the terminal --------------------------------------------------------------------


async def test_the_review_in_the_terminal_passes_over_what_an_ended_job_left(jobs: JobDesk) -> None:
    real = jobs.agent
    jobs.agent = StopsAt(jobs, SECOND)
    failed = await run(jobs)
    assert (await jobs.get(failed))["state"] == "failed"
    jobs.agent = real
    await run(jobs)

    async def send(change_set: ChangeSet, decision: Decision) -> DecisionResult:
        stored = await store(jobs.api_engine, BOB, "a session", change_set, decision)
        return await deliver(jobs.api_engine, jobs.queue, stored, jobs.desk.loan_book)

    def ask(question: str) -> str:
        return "2026-08-15" if "Date" in question else "y" if "y/n" in question else "a"

    said: list[str] = []
    await demo.review(
        jobs.desk.loan_book,
        send,
        lambda change_sets: of_ended_jobs(jobs.api_engine, change_sets),
        BOB,
        LOAN,
        ask,
        said.append,
    )
    assert "Done: 3 filings decided." in "\n".join(said)
    assert await written(jobs) == 8
