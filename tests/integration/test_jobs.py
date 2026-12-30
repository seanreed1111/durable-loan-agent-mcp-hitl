"""Starting, following, resuming and cancelling a job, on a real Postgres and the real queue.

The agent follows its script straight on the loan book here, so these tests are about the job.
``test_jobs_with_the_agent.py`` has the same with the real agent loop.
"""

import asyncio
import datetime as dt
from collections.abc import AsyncGenerator, Collection
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from loan_desk.agent.runner import AgentStopped
from loan_desk.jobs.events import add_event, events_after
from loan_desk.jobs.states import (
    ACTIVE,
    MOVES,
    JobState,
    LeaseLost,
    MoveRefused,
    WaitingFor,
    change_state,
    lock_job,
)
from loan_desk.loanbook.models import Actor, ChangeSet, LineDecision, Refused
from loan_desk.ports import AgentReport, RunLog
from tests.contracts import check_job_queue
from tests.integration.conftest import Desk
from tests.integration.job_support import JobDesk, open_job_desk
from tests.support import ALICE, LOAN

pytestmark = pytest.mark.integration

STATES: tuple[JobState, ...] = (*ACTIVE, "succeeded", "failed", "cancelled")


@pytest.fixture
async def jobs(desk: Desk) -> AsyncGenerator[JobDesk]:
    async with open_job_desk(desk) as job_desk:
        yield job_desk


def id_of(job: str) -> UUID:
    return UUID(job.removeprefix("/jobs/"))


# --- Starting ---------------------------------------------------------------------------


async def test_starting_answers_at_once_and_leaves_the_work_to_the_worker(jobs: JobDesk) -> None:
    response = await jobs.start()
    assert response.status_code == 202
    job = response.json()
    assert response.headers["Location"] == f"/jobs/{job['job_id']}"
    assert (job["state"], job["started_by"], job["loan_id"]) == ("queued", "Alice", LOAN)
    assert job["filings"] == []
    assert await jobs.queued() == [("run_job", UUID(job["job_id"]))]
    assert await jobs.get("/jobs") == [job]
    assert await jobs.proposals() == []


async def test_the_same_key_gives_the_same_job(jobs: JobDesk) -> None:
    first = await jobs.start("a key")
    again = await jobs.start("a key")
    assert (again.status_code, again.json()) == (202, first.json())
    assert again.headers["Location"] == first.headers["Location"]
    await jobs.work()
    assert (await jobs.start("a key")).json()["state"] == "waiting_for_person"  # still that job
    assert await jobs.desk.count("desk.jobs") == 1


async def test_a_key_belongs_to_one_person_and_one_request(jobs: JobDesk) -> None:
    await jobs.add_loan("other-loan")
    await jobs.start("a key")
    other = await jobs.start("a key", loan_id="other-loan")
    assert other.status_code == 409
    assert "used before, for tiny-loan" in other.json()["detail"]
    theirs = await jobs.post(
        "/jobs",
        person="Bob",
        json={"loan_id": "other-loan"},
        headers={"Idempotency-Key": "a key"},
    )
    assert theirs.status_code == 202
    assert await jobs.desk.count("desk.jobs") == 2


async def test_a_loan_has_one_active_job(jobs: JobDesk) -> None:
    job = await jobs.started()
    second = await jobs.start()
    assert second.status_code == 409
    assert second.json()["active_job"] == second.headers["Location"] == job
    await jobs.work()
    assert (await jobs.start()).status_code == 409  # waiting for a person is active too
    await jobs.post(f"{job}/cancel")
    assert (await jobs.start()).status_code == 202


async def test_many_requests_at_once_start_one_job(jobs: JobDesk) -> None:
    same_key = await asyncio.gather(*(jobs.start("a key") for _ in range(8)))
    assert {r.status_code for r in same_key} == {202}
    assert len({r.headers["Location"] for r in same_key}) == 1
    assert {r.status_code for r in await asyncio.gather(*(jobs.start() for _ in range(8)))} == {409}
    await jobs.post(f"{same_key[0].headers['Location']}/cancel")
    codes = [r.status_code for r in await asyncio.gather(*(jobs.start() for _ in range(8)))]
    assert sorted(codes) == [202] + [409] * 7


async def test_a_job_and_its_queue_entry_are_written_together(jobs: JobDesk) -> None:
    class Broken:
        async def put_run(self, conn: AsyncConnection, job_id: UUID) -> None:
            raise RuntimeError("no queue")

        put_withdrawal = put_run

    jobs.queue, real = Broken(), jobs.queue
    with pytest.raises(RuntimeError, match="no queue"):
        await jobs.start()
    assert await jobs.desk.count("desk.jobs") == 0
    jobs.queue = real
    job = await jobs.started()
    jobs.queue = Broken()
    with pytest.raises(RuntimeError, match="no queue"):
        await jobs.post(f"{job}/cancel")
    assert (await jobs.get(job))["state"] == "queued"


async def test_procrastinate_is_a_job_queue(jobs: JobDesk) -> None:
    await check_job_queue(jobs.queue, jobs.api_engine, jobs.queued)


async def test_what_cant_be_started_or_found_is_explained(jobs: JobDesk) -> None:
    unknown = await jobs.start(loan_id="no-such-loan")
    assert unknown.status_code == 404
    assert "no filings for no-such-loan" in unknown.json()["detail"]
    assert (await jobs.post("/jobs", json={"loan_id": LOAN})).status_code == 422  # no key
    assert (await jobs.start("k" * 256)).status_code == 422
    for path in ("", "/events"):
        response = await jobs.request("GET", f"/jobs/{uuid4()}{path}")
        assert response.status_code == 404
    for path in ("/resume", "/cancel"):
        assert (await jobs.post(f"/jobs/{uuid4()}{path}")).status_code == 404


async def test_requests_to_another_host_name_are_refused(jobs: JobDesk) -> None:
    """A web page can point its own name at this computer. The browser still sends that name."""
    response = await jobs.request("GET", "/jobs", headers={"Host": "evil.example"})
    assert response.status_code == 400


# --- The states -------------------------------------------------------------------------


async def test_every_move_is_allowed_or_refused_as_the_table_says(jobs: JobDesk) -> None:
    job_id = id_of(await jobs.started())
    async with jobs.api_engine.connect() as conn:
        for was in STATES:
            for to in STATES:
                await conn.execute(
                    text(
                        "UPDATE desk.jobs SET state = :was, problem = 'x', waiting_for = "
                        "CASE WHEN :was = 'waiting_for_person' THEN ARRAY['approval'] "
                        "ELSE '{}' END"
                    ),
                    {"was": was},
                )
                waiting_for: Collection[WaitingFor] = (
                    ("approval",) if to == "waiting_for_person" else ()
                )
                problem = "x" if to == "failed" else None
                if (was, to) in MOVES:
                    job = await change_state(
                        conn, job_id, to, waiting_for=waiting_for, problem=problem
                    )
                    assert (job.state, job.waiting_for) == (to, waiting_for)
                    assert (await events_after(conn, job_id))[-1].kind == to
                else:
                    with pytest.raises(MoveRefused, match=f"{was} can't become {to}"):
                        await change_state(conn, job_id, to)
        await conn.rollback()
    ends = {was for was in STATES if not any(move[0] == was for move in MOVES)}
    assert ends == {"succeeded", "cancelled"}


async def test_an_older_claim_cant_change_the_job(jobs: JobDesk) -> None:
    job_id = id_of(await jobs.started())
    async with jobs.worker_engine.begin() as conn:
        old = await change_state(conn, job_id, "running")
        await change_state(conn, job_id, "queued", epoch=old.lease_epoch)
        new = await change_state(conn, job_id, "running")
        assert new.lease_epoch > old.lease_epoch
        with pytest.raises(LeaseLost):
            await change_state(conn, job_id, "succeeded", epoch=old.lease_epoch)
        await change_state(conn, job_id, "succeeded", epoch=new.lease_epoch)


async def test_polling_misses_nothing_while_events_are_added(jobs: JobDesk) -> None:
    """Four programs add events at once, and a client that asks for what is new sees each once."""
    job = await jobs.started()

    async def add(writer: int) -> None:
        for number in range(15):
            async with jobs.worker_engine.begin() as conn:
                await lock_job(conn, id_of(job))
                await add_event(
                    conn, id_of(job), "filing_started", document_id=f"{writer}-{number}"
                )
                await asyncio.sleep(0.001 * writer)

    writers = [asyncio.create_task(add(writer)) for writer in range(4)]
    seen: list[dict] = []
    after = 0
    while len(seen) < 61:
        page = await jobs.get(f"{job}/events?after={after}")
        seen += page["events"]
        after = page["last_event_no"]
    await asyncio.gather(*writers)
    assert [event["event_no"] for event in seen] == list(range(1, 62))
    assert len({event["details"].get("document_id") for event in seen}) == 61
    assert await jobs.get(f"{job}/events?after=61") == {"events": [], "last_event_no": 61}


# --- Running ----------------------------------------------------------------------------


async def test_a_job_from_start_to_approval(jobs: JobDesk) -> None:
    job = await jobs.started()
    await jobs.work()
    waiting = await jobs.get(job)
    assert (waiting["state"], waiting["waiting_for"]) == ("waiting_for_person", ["approval"])
    assert [(f["document_id"], f["state"], f["changes"]) for f in waiting["filings"]] == [
        ("credit-agreement", "submitted", 3),
        ("amendment-1", "submitted", 2),
        ("amendment-2", "submitted", 3),
    ]
    filing = ["filing_started", "filing_submitted"]
    assert await jobs.kinds(job) == ["queued", "running", *filing * 3, "waiting_for_person"]

    # Nothing tells the job about a decision yet. Resuming it has the worker look.
    first, *others = await jobs.desk.loan_book.get_change_sets(LOAN)
    await jobs.desk.decide(first)
    assert (await jobs.post(f"{job}/resume")).status_code == 202
    await jobs.work()
    assert (await jobs.get(job))["state"] == "waiting_for_person"
    for change_set in others:
        await _approve(jobs, change_set)
    await jobs.post(f"{job}/resume")
    await jobs.work()
    assert (await jobs.get(job))["state"] == "succeeded"
    assert (await jobs.post(f"{job}/resume")).status_code == 409
    assert (await jobs.post(f"{job}/cancel")).status_code == 409


async def _approve(jobs: JobDesk, change_set: ChangeSet) -> None:
    await jobs.desk.decide(
        change_set,
        *(
            LineDecision(
                change_id=line.change_id,
                is_approved=True,
                effective_from=dt.date(2026, 8, 15) if line.is_conditional else None,
            )
            for line in change_set.lines
        ),
    )


class StubbornAgent:
    """Fails a number of times, and does the work after that."""

    def __init__(self, jobs: JobDesk, *problems: Exception) -> None:
        self._real = jobs.desk.agent
        self._problems = list(problems)

    async def run(
        self,
        actor: Actor,
        job_id: UUID,
        loan_id: str,
        *,
        log: RunLog | None = None,
        max_usd: Decimal | None = None,
    ) -> AgentReport:
        if self._problems:
            raise self._problems.pop(0)
        return await self._real.run(actor, job_id, loan_id, log=log)


async def test_a_failed_job_says_why_and_can_be_resumed(jobs: JobDesk) -> None:
    jobs.agent = StubbornAgent(jobs, AgentStopped("It lost its way."), ValueError("a bug"))
    job = await jobs.started()
    await jobs.work()
    failed = await jobs.get(job)
    assert (failed["state"], failed["attempts"]) == ("failed", 1)
    assert failed["problem"] == "It lost its way."

    await jobs.post(f"{job}/resume")
    assert (await jobs.get(job))["problem"] is None
    await jobs.work()
    assert (await jobs.get(job))["problem"] == "ValueError: a bug"
    await jobs.post(f"{job}/resume")
    await jobs.work()
    done = await jobs.get(job)
    assert (done["state"], done["attempts"]) == ("waiting_for_person", 3)


async def test_a_failed_job_cant_be_resumed_beside_another_one(jobs: JobDesk) -> None:
    jobs.agent = StubbornAgent(jobs, AgentStopped("It lost its way."))
    failed = await jobs.started()
    await jobs.work()
    other = await jobs.started()
    refused = await jobs.post(f"{failed}/resume")
    assert (refused.status_code, refused.json()["active_job"]) == (409, other)
    assert (await jobs.post(f"{failed}/cancel")).json()["state"] == "cancelled"


async def test_only_the_person_who_started_a_job_can_resume_or_cancel_it(jobs: JobDesk) -> None:
    job = await jobs.started()
    for what in ("resume", "cancel"):
        refused = await jobs.post(f"{job}/{what}", person="Bob")
        assert refused.status_code == 403
        assert "Alice started this job" in refused.json()["detail"]
    assert (await jobs.request("GET", job, person="Bob")).status_code == 200
    assert (await jobs.get(job))["state"] == "queued"


async def test_a_job_that_is_under_way_cant_be_resumed(jobs: JobDesk) -> None:
    job = await jobs.started()
    assert (await jobs.post(f"{job}/resume")).status_code == 409
    assert await jobs.queued() == [("run_job", id_of(job))]


# --- Cancelling -------------------------------------------------------------------------


class WaitingAgent(StubbornAgent):
    """Submits everything, and then doesn't come back."""

    def __init__(self, jobs: JobDesk) -> None:
        super().__init__(jobs)
        self.has_submitted = asyncio.Event()
        self.was_stopped = False

    async def run(self, *args, **options) -> AgentReport:
        await super().run(*args, **options)
        self.has_submitted.set()
        try:
            await asyncio.sleep(3600)
        finally:
            self.was_stopped = True
        raise AssertionError


async def test_a_job_that_is_cancelled_in_the_queue_never_runs(jobs: JobDesk) -> None:
    job = await jobs.started()
    assert (await jobs.post(f"{job}/cancel")).status_code == 202
    await jobs.work()
    assert await jobs.kinds(job) == ["queued", "cancelled"]
    assert await jobs.proposals() == []


async def test_cancelling_takes_back_what_nobody_has_decided(jobs: JobDesk) -> None:
    job = await jobs.started()
    await jobs.work()
    first, *_ = await jobs.desk.loan_book.get_change_sets(LOAN)
    await jobs.desk.decide(first)
    assert (await jobs.post(f"{job}/cancel")).json()["state"] == "cancelled"
    await jobs.work()
    assert await jobs.proposals() == ["decided", "withdrawn", "withdrawn"]
    assert (await jobs.get(f"{job}/events"))["events"][-1]["details"] == {
        "document_ids": ["amendment-1", "amendment-2"]
    }
    again = await jobs.post(f"{job}/cancel")  # safe to repeat
    assert (again.status_code, again.json()["state"]) == (202, "cancelled")
    await jobs.work()
    assert (await jobs.kinds(job)).count("proposals_withdrawn") == 1


async def test_cancelling_a_running_job_stops_the_agent(jobs: JobDesk) -> None:
    jobs.agent = agent = WaitingAgent(jobs)
    async with jobs.working():
        job = await jobs.started()
        await agent.has_submitted.wait()
        await jobs.post(f"{job}/cancel")
        async with asyncio.timeout(10):
            while not agent.was_stopped or "pending" in await jobs.proposals():  # noqa: ASYNC110
                await asyncio.sleep(0.05)
    assert await jobs.proposals() == ["withdrawn"] * 3
    assert (await jobs.get(job))["state"] == "cancelled"
    assert (await jobs.get(job))["attempts"] == 0


async def test_the_loan_book_being_down_only_delays_the_withdrawal(jobs: JobDesk) -> None:
    job = await jobs.started()
    await jobs.work()
    real = jobs.book

    class Down:
        async def get_change_sets(self, *_: object, **__: object) -> list[ChangeSet]:
            raise ConnectionError("down")

        withdraw_change_set = get_change_sets

    jobs.book = Down()  # ty: ignore[invalid-assignment]
    await jobs.post(f"{job}/cancel")
    await jobs.work()
    assert "pending" in await jobs.proposals()
    assert await jobs.queued() == [("withdraw_proposals", id_of(job))]  # for a second try
    jobs.book = real
    await asyncio.sleep(2)
    await jobs.work()
    assert await jobs.proposals() == ["withdrawn"] * 3


async def test_a_job_has_one_loan(jobs: JobDesk) -> None:
    job_id = id_of(await jobs.started())
    await jobs.work()
    await jobs.add_loan("other-loan")
    with pytest.raises(Refused, match="This job is for tiny-loan") as refused:
        await jobs.desk.loan_book.submit_change_set(
            ALICE, job_id, "other-loan", "credit-agreement", has_no_changes=True
        )
    assert refused.value.code == "wrong_loan"


# --- Stopping the worker ----------------------------------------------------------------


async def test_a_worker_that_stops_puts_its_job_back(
    jobs: JobDesk, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("loan_desk.jobs.queue.STOP_AFTER_SECONDS", 0.2)
    real, jobs.agent = jobs.agent, WaitingAgent(jobs)
    async with jobs.working():
        job = await jobs.started()
        await jobs.agent.has_submitted.wait()
    assert jobs.agent.was_stopped
    back = await jobs.get(job)
    assert (back["state"], back["attempts"]) == ("queued", 0)
    assert await jobs.queued() == [("run_job", id_of(job))]
    jobs.agent = real
    await jobs.work()
    assert (await jobs.get(job))["state"] == "waiting_for_person"
    assert await jobs.proposals() == ["pending"] * 3  # and nothing twice
