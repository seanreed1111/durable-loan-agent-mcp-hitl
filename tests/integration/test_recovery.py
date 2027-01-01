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
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from psycopg import OperationalError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from loan_desk.agent.memory import NewNote
from loan_desk.agent.runner import AgentStopped, OutOfCredit, TryFailed
from loan_desk.agent.scripted import Script, read_script
from loan_desk.db import CONNECTION_OPTIONS, open_engine
from loan_desk.jobs.filing_loop import FilingLoop
from loan_desk.jobs.reconciler import Reconciler
from loan_desk.jobs.spend import record_use
from loan_desk.jobs.states import Job, LeaseLost, change_state, find_job
from loan_desk.jobs.steps import RESUMES_WITHIN, MemoryJobRecord, PostgresJobRecord
from loan_desk.jobs.transactions import write
from loan_desk.loanbook.models import ChangeSet, LineDecision
from loan_desk.ports import FilingTask, JobRun, ModelUse
from tests.contracts import check_job_record
from tests.direct_agent import DirectAgent
from tests.integration.conftest import Desk
from tests.integration.job_support import JobDesk, open_job_desk
from tests.support import ALICE, BOB, LOAN, TINY_LOAN_SCRIPT, FixedClock

pytestmark = pytest.mark.integration

BOBS_FIRST, BOBS_LINES = (f.lines[:1] for f in read_script(TINY_LOAN_SCRIPT).filings[1:])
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


async def test_a_job_that_cant_be_looked_at_now_doesnt_keep_the_others_waiting(
    jobs: JobDesk,
) -> None:
    """A worker can be paused in the middle of a transaction, and then it holds the job's row."""
    await jobs.add_loan("aaa")
    held, other = await jobs.started(), (await jobs.start(loan_id="aaa")).headers["Location"]
    async with jobs.worker_engine.begin() as conn:
        for job in (held, other):
            await change_state(conn, id_of(job), "running", claim_id=uuid4())
    async with jobs.desk.owner.connect() as holder:
        lock = text("SELECT FROM desk.jobs WHERE job_id = :id FOR UPDATE")
        await holder.execute(lock, {"id": id_of(held)})
        assert await asyncio.wait_for(jobs.reconciler().reconcile(), 10) == [id_of(other)]
    assert await jobs.reconciler().reconcile() == [id_of(held)]


@pytest.mark.parametrize("in_a_batch", [False, True])
async def test_a_paused_transaction_is_ended_and_done_again(
    jobs: JobDesk, monkeypatch: pytest.MonkeyPatch, in_a_batch: bool
) -> None:
    """Otherwise it would hold the job's row for as long as the pause lasts."""
    for engine in (jobs.worker_engine, jobs.api_engine):
        async with engine.connect() as conn:
            assert await conn.scalar(text("SHOW transaction_timeout")) == "15s"
    monkeypatch.setitem(CONNECTION_OPTIONS, "desk_worker", "-c transaction_timeout=300ms")
    tries = 0

    async def pause_once(conn: AsyncConnection) -> int:
        nonlocal tries
        tries += 1
        await conn.execute(text("SELECT 1"))
        if tries == 1 and in_a_batch:  # as in the middle of an INSERT of many rows
            raw = (await conn.get_raw_connection()).driver_connection
            assert raw is not None
            async with raw.pipeline():
                await raw.execute("SELECT 1")
                await asyncio.sleep(1)
        elif tries == 1:
            await asyncio.sleep(1)
        return await conn.scalar(text("SELECT 7")) or 0

    async with open_engine(jobs.desk.settings, "desk_worker") as engine:
        assert await write(engine, pause_once) == 7
    assert tries == 2


async def test_a_worker_whose_row_was_removed_signs_in_again(jobs: JobDesk) -> None:
    """As another worker does with it after a long pause, such as that of a laptop asleep."""
    async with jobs.working():
        async with asyncio.timeout(10):
            while not await jobs.desk.count("desk.procrastinate_workers"):  # noqa: ASYNC110
                await asyncio.sleep(0.05)
        async with jobs.desk.owner.begin() as conn:
            await conn.exec_driver_sql("DELETE FROM desk.procrastinate_workers")
        job = await jobs.started()
        assert (await jobs.until(job, "waiting_for_person"))["waiting_for"] == ["approval"]


@pytest.mark.parametrize("first", range(1, 6))
@pytest.mark.parametrize("was_carried_out", [True, False])
async def test_a_commit_whose_answer_is_lost_changes_nothing_in_the_end(
    jobs: JobDesk, agent: Agent, monkeypatch: pytest.MonkeyPatch, was_carried_out: bool, first: int
) -> None:
    """The connection breaks at one commit of a job, then at a later one of the next job, and so on
    until every commit had its turn. The worker can't know whether Postgres still carried that
    commit out, and does it again."""
    dialect = jobs.worker_engine.sync_engine.dialect
    commit = dialect.do_commit
    commits, breaks_at = 0, 0

    def breaking(connection: Any) -> None:
        nonlocal commits
        commits += 1
        if commits == breaks_at and not was_carried_out:
            connection.rollback()
        else:
            commit(connection)
        if commits == breaks_at:
            raise OperationalError("server closed the connection unexpectedly")

    monkeypatch.setattr(dialect, "do_commit", breaking)
    monkeypatch.setattr("loan_desk.jobs.transactions.WAIT_SECONDS", 0)
    # As if a model had been used, which is what makes a stored conversation worth resuming.
    monkeypatch.setattr(PostgresJobRecord, "_is_warm", AsyncMock(return_value=True))
    expected, rounds = None, [0, *range(first, 100, 5)]  # nothing breaks in the first round
    for cancelled, number in enumerate(rounds):
        agent.first = {"amendment-1": [TryFailed("It lost its way.")]}
        commits, breaks_at = 0, number
        job = await jobs.started()
        await jobs.work()
        now = await jobs.get(job)
        end = (now["state"], [f["attempts"] for f in now["filings"]], await jobs.kinds(job))
        expected = expected or end
        assert end == expected, f"after a break at commit {number}"
        assert len(await _entries(jobs, "withdraw_proposals")) == cancelled
        if commits < number:  # there are no more
            break
        breaks_at = 0
        await jobs.post(f"{job}/cancel")
        await jobs.work()
    assert expected is not None
    assert expected[:2] == ("waiting_for_person", [1, 2, 1])
    assert breaks_at > 20


# --- Without checkpoints ----------------------------------------------------------------


async def test_a_worker_that_skips_checkpoints_begins_again_at_the_first_filing(
    jobs: JobDesk, agent: Agent
) -> None:
    """For the kill benchmark. Nothing of the dead worker's run is left, and nothing is there
    twice."""
    jobs.skips_checkpoints = True
    job = await jobs.started()
    async with dead_worker(jobs, agent, at="amendment-2"):
        record = await _record_of(jobs, job)
        await record.save_note("amendment-2", NewNote(key="read-it", text="From the first run."))
        agent.tasks.clear()
        assert await jobs.reconciler().reconcile() == [id_of(job)]
        await jobs.work()
        done = await jobs.get(job)
    assert (done["waiting_for"], done["problem"]) == (["approval"], None)
    assert agent.asked == [*FILINGS, *FILINGS]
    assert [f["attempts"] for f in done["filings"]] == [2, 2, 2]  # the limit still counts them
    assert sorted(await jobs.proposals()) == ["pending"] * 3 + ["withdrawn"] * 2
    events = (await jobs.get(f"{job}/events"))["events"]
    begun = [e["details"]["resumes_conversation"] for e in events if e["kind"] == "filing_started"]
    assert not begun[len(FILINGS)]  # a new conversation, and then the run goes on in its own
    reopened = [e["details"]["document_id"] for e in events if e["kind"] == "filing_reopened"]
    assert sorted(reopened) == ["amendment-1", "credit-agreement"]
    for task in agent.tasks:
        assert "From the first run." not in task.job_state
    first = agent.tasks[0].job_state
    assert "submitted" not in first


async def test_it_also_goes_again_through_a_filing_that_changes_nothing(
    jobs: JobDesk, agent: Agent
) -> None:
    """The loan book can't take that back. So the worker has to remember that it hasn't looked."""
    first, second, third = read_script(TINY_LOAN_SCRIPT).filings
    empty = second.model_copy(update={"lines": ()})
    agent._real = DirectAgent(Script(filings=(first, empty, third)), jobs.desk.loan_book)
    jobs.skips_checkpoints = True
    job = await jobs.started()
    async with dead_worker(jobs, agent, at="amendment-2"):
        assert await jobs.reconciler().reconcile() == [id_of(job)]
        await jobs.work()
    assert (await jobs.get(job))["waiting_for"] == ["approval"]
    assert agent.asked == [*FILINGS, *FILINGS]
    assert sorted(await jobs.proposals()) == ["no_changes", "pending", "pending", "withdrawn"]


async def test_what_a_person_has_decided_stays_without_checkpoints_too(
    jobs: JobDesk, agent: Agent
) -> None:
    job = await jobs.started()
    await jobs.work()
    assert (await jobs.decide(await jobs.latest("credit-agreement"))).status_code == 200
    jobs.skips_checkpoints = True
    assert (await jobs.post(f"{job}/resume")).status_code == 202
    await jobs.work()
    assert agent.asked == [*FILINGS, *FILINGS[1:]]
    assert sorted(await jobs.proposals()) == [
        "decided",
        "pending",
        "pending",
        "withdrawn",
        "withdrawn",
    ]


async def _record_of(jobs: JobDesk, job: str) -> PostgresJobRecord:
    async with jobs.worker_engine.connect() as conn:
        return PostgresJobRecord(jobs.worker_engine, await find_job(conn, id_of(job)), jobs.limits)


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


async def test_a_job_whose_number_the_loan_book_refuses_fails_and_doesnt_go_round(
    jobs: JobDesk, agent: Agent
) -> None:
    """Only the person who started the job could do this to it, through another MCP client."""
    job = await jobs.started()
    await jobs.desk.loan_book.start_run(ALICE, id_of(job), LOAN, 1_000)
    await jobs.work()
    failed = await jobs.get(job)
    assert failed["state"] == "failed"
    assert "another worker has taken it over" in failed["problem"]
    assert agent.asked == []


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


async def test_a_proposal_that_the_agent_replaces_later_is_the_one_that_is_shown(
    jobs: JobDesk, agent: Agent
) -> None:
    script = {f.document_id: f for f in read_script(TINY_LOAN_SCRIPT).filings}
    work_on, book = agent.work_on, jobs.desk.loan_book

    async def replacing(task: FilingTask, *args: Any, **options: Any) -> str:
        if task.filing.document_id == "amendment-2":
            run, first = task.run, script["amendment-1"]
            names = (run.actor, run.job_id, run.loan_id, "amendment-1")
            await book.withdraw_change_set(*names, epoch=run.epoch)
            await book.propose_changes(*names, first.lines[:1], first.facilities, epoch=run.epoch)
            await book.submit_change_set(*names, epoch=run.epoch)
        return await work_on(task, *args, **options)

    agent.work_on = replacing
    job = await jobs.started()
    await jobs.work()
    assert [f["changes"] for f in (await jobs.get(job))["filings"]] == [3, 1, 3]
    (step,) = await jobs.desk.rows(
        "SELECT change_set_id FROM desk.job_steps WHERE document_id = 'amendment-1'"
    )
    found = await book.get_change_sets(LOAN, status="pending")
    assert step["change_set_id"] == found[1].change_set_id


async def test_what_somebody_else_proposed_under_the_jobs_id_isnt_the_jobs(
    jobs: JobDesk, agent: Agent
) -> None:
    """The loan book takes any job id. So the job neither counts such a proposal as its own, nor
    lets it stop a cancel."""
    job = await jobs.started()
    names = (BOB, id_of(job), LOAN)
    await jobs.desk.loan_book.propose_changes(*names, "amendment-1", BOBS_FIRST)
    await jobs.desk.loan_book.submit_change_set(*names, "amendment-1")
    await jobs.desk.loan_book.propose_changes(*names, "amendment-2", BOBS_LINES)
    agent.first = {"amendment-2": [AgentStopped("It can't go on.")]}
    await jobs.work()
    assert agent.asked == FILINGS
    await jobs.post(f"{job}/cancel")
    await jobs.work()
    sets = await jobs.desk.loan_book.get_change_sets(LOAN)
    assert {(s.proposed_by, s.document_id, s.status) for s in sets} == {
        (ALICE.subject, "credit-agreement", "withdrawn"),
        (ALICE.subject, "amendment-1", "withdrawn"),
        (BOB.subject, "amendment-1", "pending"),
        (BOB.subject, "amendment-2", "draft"),
    }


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
    assert len((await loop.run(JobRun(ALICE, uuid4(), LOAN))).submitted) == 3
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
    assert "- credit-agreement: settled by another job" in agent.tasks[-1].job_state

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
