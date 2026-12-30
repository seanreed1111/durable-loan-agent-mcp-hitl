"""Finding lost jobs, and carrying on where they stopped, on a real Postgres and the real queue.

The workers here are in the test's own process, and "dead" means that they look silent. The same
with real kills is in ``test_kill_a_worker.py``.
"""

import asyncio
import datetime as dt
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest

from loan_desk.agent.runner import AgentStopped, OutOfCredit, TryFailed
from loan_desk.jobs.filing_loop import FilingLoop
from loan_desk.jobs.reconciler import Reconciler
from loan_desk.jobs.spend import record_use
from loan_desk.jobs.states import Job, LeaseLost, change_state
from loan_desk.jobs.steps import RESUMES_WITHIN, MemoryJobRecord, PostgresJobRecord
from loan_desk.loanbook.models import ChangeSet, LineDecision
from loan_desk.ports import FilingTask, JobRun, ModelUse
from tests.contracts import check_job_record
from tests.integration.conftest import Desk
from tests.integration.job_support import JobDesk, open_job_desk
from tests.support import ALICE, LOAN, FixedClock

pytestmark = pytest.mark.integration

FILINGS = ["credit-agreement", "amendment-1", "amendment-2"]


@pytest.fixture
async def jobs(desk: Desk) -> AsyncGenerator[JobDesk]:
    async with open_job_desk(desk) as job_desk:
        yield job_desk


def id_of(job: str) -> UUID:
    return UUID(job.removeprefix("/jobs/"))


class Agent:
    """Does the work, notes for which filings, and does something else first where a test says."""

    def __init__(self, jobs: JobDesk) -> None:
        self._real = jobs.desk.agent
        self.asked: list[str] = []
        self.tasks: list[FilingTask] = []
        self.first: dict[str, list[Exception]] = {}
        self.hangs_at: str | None = None
        self.is_hanging = asyncio.Event()

    async def work_on(self, task: FilingTask, *args: Any, **options: Any) -> str:
        name = task.filing.document_id
        self.asked.append(name)
        self.tasks.append(task)
        if name == self.hangs_at:
            self.is_hanging.set()
            await asyncio.sleep(3600)
        if self.first.get(name):
            raise self.first[name].pop(0)
        return await self._real.work_on(task, *args, **options)


@pytest.fixture
def agent(jobs: JobDesk) -> Agent:
    jobs.agent = agent = Agent(jobs)
    return agent


@asynccontextmanager
async def dead_worker(jobs: JobDesk, agent: Agent, at: str) -> AsyncGenerator[None]:
    """Until the end of the block, a worker hangs in the middle of a filing and looks dead."""
    agent.hangs_at = at
    async with jobs.working():
        await asyncio.wait_for(agent.is_hanging.wait(), 10)
        await jobs.silence()
        agent.hangs_at = None
        agent.is_hanging.clear()
        yield


# --- Finding lost jobs ------------------------------------------------------------------


async def test_a_job_of_a_dead_worker_goes_back_in_the_queue_and_on_from_there(
    jobs: JobDesk, agent: Agent
) -> None:
    job = await jobs.started()
    async with dead_worker(jobs, agent, at="amendment-1"):
        assert await jobs.reconciler().reconcile() == [id_of(job)]
        back = await jobs.get(job)
        assert (back["state"], back["attempts"]) == ("queued", 0)
        assert [f["state"] for f in back["filings"]] == ["submitted", "started", "not_started"]
        last = (await jobs.get(f"{job}/events"))["events"][-1]
        assert last["details"] == {"reason": "its worker stopped without a word"}
        assert await jobs.queued() == [("run_job", id_of(job))]
        assert await _entries(jobs) == ["failed", "todo"]  # the old one was closed
        assert await jobs.reconciler().reconcile() == []

        await jobs.work()
        done = await jobs.get(job)
    assert done["waiting_for"] == ["approval"]
    assert [f["attempts"] for f in done["filings"]] == [1, 2, 1]
    assert agent.asked == ["credit-agreement", "amendment-1", "amendment-1", "amendment-2"]
    assert await jobs.proposals() == ["pending"] * 3


async def _entries(jobs: JobDesk, task: str = "run_job") -> list[str]:
    rows = await jobs.desk.rows(
        "SELECT status FROM desk.procrastinate_jobs WHERE task_name = :task ORDER BY id", task=task
    )
    return [row["status"] for row in rows]


async def test_a_job_that_somebody_works_on_or_that_waits_is_left_alone(
    jobs: JobDesk, agent: Agent
) -> None:
    job = await jobs.started()
    assert await jobs.reconciler().reconcile() == []  # it is in the queue
    agent.hangs_at = "amendment-1"
    async with jobs.working():
        await asyncio.wait_for(agent.is_hanging.wait(), 10)
        assert await jobs.reconciler().reconcile() == []
        assert (await jobs.get(job))["state"] == "running"
        await jobs.post(f"{job}/cancel")
    await jobs.silence()
    assert await jobs.reconciler().reconcile() == []


@pytest.mark.parametrize("status", ["doing", "failed", "succeeded"])
async def test_a_queued_job_whose_entry_got_lost_gets_a_new_one(jobs: JobDesk, status: str) -> None:
    """A claim that Postgres cut off can leave this behind, or ten tries that all failed."""
    job = await jobs.started()
    async with jobs.desk.owner.begin() as conn:
        await conn.exec_driver_sql("SET LOCAL search_path = desk")
        await conn.exec_driver_sql(f"UPDATE procrastinate_jobs SET status = '{status}'")
    assert await jobs.reconciler().reconcile() == [id_of(job)]
    await jobs.work()
    assert (await jobs.get(job))["state"] == "waiting_for_person"


async def test_a_running_job_that_no_worker_has_is_put_back(jobs: JobDesk) -> None:
    """A worker that found no Postgres for over a minute gives up, but it is alive."""
    job = await jobs.started()
    async with jobs.worker_engine.begin() as conn:
        await change_state(conn, id_of(job), "running", claim_id=uuid4())
    # Its entry waits for another try, but whoever takes that leaves a running job alone.
    assert await jobs.queued() == [("run_job", id_of(job))]
    assert await jobs.reconciler().reconcile() == [id_of(job)]
    await jobs.work()
    assert (await jobs.get(job))["state"] == "waiting_for_person"
    assert (await jobs.kinds(job)).count("running") == 2  # two entries, but one more run


async def test_many_workers_that_find_the_same_job_put_it_back_once(
    jobs: JobDesk, agent: Agent
) -> None:
    job = await jobs.started()
    async with dead_worker(jobs, agent, at="amendment-1"):
        found = await asyncio.gather(*(jobs.reconciler().reconcile() for _ in range(6)))
        assert [ids for ids in found if ids] == [[id_of(job)]]
        assert await jobs.queued() == [("run_job", id_of(job))]


async def test_a_withdrawal_of_a_dead_worker_is_done_by_the_next_one(
    jobs: JobDesk, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = await jobs.started()
    await jobs.work()
    real, has_begun = jobs.book, asyncio.Event()

    class Hanging:
        async def start_run(self, *_: object) -> None:
            has_begun.set()
            await asyncio.sleep(3600)

        withdraw_change_set = get_change_sets = start_run

    jobs.book = Hanging()  # ty: ignore[invalid-assignment]
    async with jobs.working():
        await jobs.post(f"{job}/cancel")
        await asyncio.wait_for(has_begun.wait(), 10)
        await jobs.silence()
        jobs.book = real
        await jobs.reconciler().reconcile()
        assert await jobs.queued() == [("withdraw_proposals", id_of(job))]
        assert await _entries(jobs, "withdraw_proposals") == ["failed", "todo"]
        await jobs.work()
        assert await jobs.proposals() == ["withdrawn"] * 3


async def test_after_a_pause_of_the_whole_computer_nobody_is_taken_for_dead(
    jobs: JobDesk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All workers look silent when it wakes up. They get one round to show that they are back."""
    slept = iter([0.0, 30.0, 30.0, 8000.0, 8000.0, 8030.0])
    looks: list[str] = []
    naps = 0

    async def nap(_: float) -> None:
        nonlocal naps
        naps += 1
        looks.append("nap")
        if naps == 4:
            raise asyncio.CancelledError

    reconciler = Reconciler(
        jobs.worker_engine, jobs.queue, silent_after=60, every=30, now=lambda: next(slept, 9000.0)
    )

    async def look() -> list[UUID]:
        looks.append("look")
        return []

    monkeypatch.setattr(reconciler, "reconcile", look)
    monkeypatch.setattr("loan_desk.jobs.reconciler.asyncio.sleep", nap)
    with pytest.raises(asyncio.CancelledError):
        await reconciler.run_forever()
    assert looks == ["look", "nap", "look", "nap", "nap", "look", "nap"]


async def test_an_error_doesnt_end_the_search(
    jobs: JobDesk, monkeypatch: pytest.MonkeyPatch
) -> None:
    reconciler = Reconciler(jobs.worker_engine, jobs.queue, silent_after=60, every=0.01)
    looked_twice = asyncio.Event()
    looks = 0

    async def look() -> list[UUID]:
        nonlocal looks
        looks += 1
        if looks == 1:
            raise ConnectionError("Postgres is away")
        looked_twice.set()
        return []

    monkeypatch.setattr(reconciler, "reconcile", look)
    task = asyncio.create_task(reconciler.run_forever())
    await asyncio.wait_for(looked_twice.wait(), 5)
    task.cancel()


# --- One worker at a time ---------------------------------------------------------------


async def test_a_worker_whose_claim_got_lost_doesnt_take_another_ones_for_its_own(
    jobs: JobDesk,
) -> None:
    """A job can have two entries, after it was put back. So two workers may claim it at once."""
    job = await jobs.started()
    async with jobs.worker_engine.begin() as conn:
        theirs = await change_state(conn, id_of(job), "running", claim_id=uuid4())
    worker = jobs.worker()
    assert await worker._claim(id_of(job), uuid4()) is None
    # Nor does it put the job back when it has to stop.
    async with jobs.worker_engine.begin() as conn:
        assert not await worker._put_back(conn, id_of(job), uuid4())
    assert (await jobs.get(job))["state"] == "running"
    assert theirs.claim_id is not None
    again = await worker._claim(id_of(job), theirs.claim_id)  # but its own it does recognise
    assert again == theirs


async def test_nothing_of_an_older_run_is_written_down(jobs: JobDesk, desk: Desk) -> None:
    old = await _claimed(jobs)
    record = PostgresJobRecord(jobs.worker_engine, old, jobs.limits)
    filings = await desk.filings.list_filings(LOAN)
    await record.plan(filings)
    await record.begin(FILINGS[0], 1)
    async with jobs.worker_engine.begin() as conn:
        await change_state(conn, old.job_id, "queued")
        await change_state(conn, old.job_id, "running")
    (change_set, *_) = await desk.run_agent()
    for late in (
        record.plan(filings),
        record.begin(FILINGS[0], 2),
        record.note_problem(FILINGS[0], "x"),
        record.finish(change_set),
        record.drop(FILINGS[1]),
        record.forget_session(),
    ):
        with pytest.raises(LeaseLost):
            await late
    assert [(s.state, s.attempts) for s in await record.steps()] == [
        ("running", 1),
        ("pending", 0),
        ("pending", 0),
    ]


async def _claimed(jobs: JobDesk) -> Job:
    job = await jobs.started()
    async with jobs.worker_engine.begin() as conn:
        return await change_state(conn, id_of(job), "running", claim_id=uuid4())


# --- Carrying on ------------------------------------------------------------------------


async def test_both_records_keep_the_same_promises(jobs: JobDesk, desk: Desk) -> None:
    filings = await desk.filings.list_filings(LOAN)
    await check_job_record(MemoryJobRecord(), filings)
    job = await _claimed(jobs)
    await check_job_record(PostgresJobRecord(jobs.worker_engine, job, jobs.limits), filings)


async def test_a_try_that_fails_is_followed_by_another_one(jobs: JobDesk, agent: Agent) -> None:
    agent.first = {"amendment-1": [TryFailed("It lost its way."), TryFailed("And again.")]}
    job = await jobs.started()
    await jobs.work()
    done = await jobs.get(job)
    assert (done["waiting_for"], done["attempts"]) == (["approval"], 1)
    assert [f["attempts"] for f in done["filings"]] == [1, 3, 1]
    first, second, third = [t for t in agent.tasks if t.filing.document_id == "amendment-1"]
    assert (first.is_first_try, first.problem) == (True, None)
    assert (second.is_first_try, second.problem) == (False, "It lost its way.")
    assert third.problem == "And again."
    # What went wrong may be in the conversation, so each of them is a new one.
    assert len({t.session.session_id for t in (first, second, third)}) == 3


async def test_after_too_many_tries_the_job_fails_and_a_person_can_give_it_new_ones(
    jobs: JobDesk, agent: Agent
) -> None:
    jobs.max_attempts = 2
    agent.first = {"amendment-1": [TryFailed("It lost its way.")] * 2}
    job = await jobs.started()
    await jobs.work()
    failed = await jobs.get(job)
    assert failed["state"] == "failed"
    assert failed["problem"] == (
        "The agent didn't finish amendment-1 in 2 tries. The last one: It lost its way."
    )
    assert failed["filings"][1]["problem"] == "It lost its way."
    await jobs.post(f"{job}/resume")
    assert [f["attempts"] for f in (await jobs.get(job))["filings"]] == [1, 0, 0]
    await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]
    assert agent.asked == [FILINGS[0], *[FILINGS[1]] * 3, FILINGS[2]]


async def test_a_filing_that_kills_every_worker_doesnt_go_round_for_ever(
    jobs: JobDesk, agent: Agent
) -> None:
    jobs.max_attempts = 2
    job = await jobs.started()
    for _ in range(2):
        async with dead_worker(jobs, agent, at="amendment-1"):
            await jobs.reconciler().reconcile()
    await jobs.work()
    failed = await jobs.get(job)
    assert failed["state"] == "failed"
    assert "in 2 tries. The last one: its worker was stopped" in failed["problem"]


async def test_a_run_that_was_cut_short_uses_up_no_try(
    jobs: JobDesk, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("loan_desk.jobs.queue.STOP_AFTER_SECONDS", 0)
    agent.hangs_at = "amendment-1"
    async with jobs.working():
        job = await jobs.started()
        await asyncio.wait_for(agent.is_hanging.wait(), 10)
    assert [f["attempts"] for f in (await jobs.get(job))["filings"]] == [1, 0, 0]
    agent.hangs_at = None
    agent.first = {"amendment-1": [OutOfCredit("The credit is used up.")]}
    await jobs.work()
    waiting = await jobs.get(job)
    assert waiting["waiting_for"] == ["spend_limit"]
    assert [f["attempts"] for f in waiting["filings"]] == [1, 0, 0]


async def test_an_agent_that_takes_too_long_is_stopped_and_asked_again(desk: Desk) -> None:
    class Slow:
        tries = 0

        async def work_on(self, *args: Any, **options: Any) -> str:
            self.tries += 1
            if self.tries == 1:
                await asyncio.sleep(3600)
            return await desk.agent.work_on(*args, **options)

    agent, record = Slow(), MemoryJobRecord()
    loop = FilingLoop(agent, desk.loan_book, desk.filings, record, stop_after=0.5)
    assert len(await loop.run(JobRun(ALICE, uuid4(), LOAN))) == 3
    assert (agent.tries, [step.attempts for step in await record.steps()]) == (4, [2, 1, 1])


async def test_what_trying_again_wouldnt_help_ends_the_job_at_once(
    jobs: JobDesk, agent: Agent
) -> None:
    agent.first = {"credit-agreement": [AgentStopped("It has tools it shouldn't have.")]}
    job = await jobs.started()
    await jobs.work()
    assert (await jobs.get(job))["state"] == "failed"
    assert agent.asked == ["credit-agreement"]


# --- Which conversation to resume -------------------------------------------------------


async def test_a_conversation_is_resumed_for_five_minutes(jobs: JobDesk, desk: Desk) -> None:
    """After that the model's cache is gone. Then starting again from the job's state is cheaper."""
    began = dt.datetime(2026, 12, 30, 12, tzinfo=dt.UTC)
    clock = FixedClock(began)
    job = await _claimed(jobs)
    record = PostgresJobRecord(jobs.worker_engine, job, replace(jobs.limits, clock=clock))
    await record.plan(await desk.filings.list_filings(LOAN))
    first = await record.begin(FILINGS[0], 1)
    assert not first.is_resumed
    await record.transcripts.append(
        {"project_key": "folder", "session_id": str(first.session_id)},
        [{"type": "user", "uuid": "1"}],
    )
    async with jobs.worker_engine.begin() as conn:
        await record_use(conn, job.job_id, 1, "scripted", _use(began))

    clock.moment = began + RESUMES_WITHIN - dt.timedelta(seconds=1)
    assert await record.begin(FILINGS[0], 2) == (first.session_id, True)
    clock.moment = began + RESUMES_WITHIN
    late = await record.begin(FILINGS[0], 3)
    assert not late.is_resumed
    assert late.session_id != first.session_id


def _use(at: dt.datetime) -> ModelUse:
    return ModelUse(
        message_id="m",
        document_id=FILINGS[0],
        model="x",
        started_at=at,
        seconds=1,
        input_tokens=1,
        output_tokens=1,
        cache_write_tokens=0,
        cache_read_tokens=0,
        usd=Decimal(0),
    )


# --- Filings that are settled -----------------------------------------------------------


async def _decide(jobs: JobDesk, change_set: ChangeSet, *, approves: bool = True) -> None:
    await jobs.desk.decide(
        change_set,
        *(
            LineDecision(
                change_id=line.change_id,
                is_approved=approves,
                reject_reason=None if approves else "Not this one.",
                effective_from=dt.date(2026, 8, 15) if approves and line.is_conditional else None,
            )
            for line in change_set.lines
        ),
    )


async def test_a_new_job_only_goes_through_what_isnt_settled(jobs: JobDesk, agent: Agent) -> None:
    job = await jobs.started()
    await jobs.work()
    agreement, first, _ = await jobs.desk.loan_book.get_change_sets(LOAN)
    await _decide(jobs, agreement)
    await _decide(jobs, first, approves=False)  # all of it, so the next job may do better
    await jobs.post(f"{job}/cancel")
    await jobs.work()

    agent.asked.clear()
    job = await jobs.started()
    await jobs.work()
    second = await jobs.get(job)
    assert second["waiting_for"] == ["approval"]
    assert agent.asked == [f["document_id"] for f in second["filings"]] == FILINGS[1:]
    assert "- credit-agreement: settled before this job" in agent.tasks[-1].job_state

    for change_set in await jobs.desk.loan_book.get_change_sets(LOAN, status="pending"):
        await _decide(jobs, change_set)
    await jobs.post(f"{job}/resume")
    await jobs.work()
    assert (await jobs.get(job))["state"] == "succeeded"

    agent.asked.clear()
    job = await jobs.started()
    await jobs.work()
    third = await jobs.get(job)
    assert (third["state"], third["filings"], agent.asked) == ("succeeded", [], [])


async def test_a_failed_job_leaves_out_what_another_one_has_settled_meanwhile(
    jobs: JobDesk, agent: Agent
) -> None:
    agent.first = {"amendment-1": [AgentStopped("It can't go on.")]}
    failed = await jobs.started()
    await jobs.work()
    other = await jobs.started()
    await jobs.work()
    for change_set in await jobs.desk.loan_book.get_change_sets(LOAN):
        if change_set.job_id == id_of(other):
            await _decide(jobs, change_set)
    await jobs.post(f"{other}/resume")
    await jobs.work()
    assert (await jobs.get(other))["state"] == "succeeded"

    agent.asked.clear()
    assert (await jobs.post(f"{failed}/resume")).status_code == 202
    await jobs.work()
    now = await jobs.get(failed)
    assert agent.asked == []
    assert [f["document_id"] for f in now["filings"]] == ["credit-agreement"]
