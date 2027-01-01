"""The agent's notes in the database: whose they are, and who can write them."""

import asyncio
from collections.abc import AsyncGenerator
from uuid import UUID, uuid4

import pytest

from loan_desk.agent.memory import MOST_NOTES, CannotNote, NewNote
from loan_desk.jobs.states import LeaseLost, change_state
from loan_desk.jobs.steps import PostgresJobRecord
from tests.integration.conftest import Desk
from tests.integration.job_support import JobDesk, open_job_desk
from tests.support import LOAN

pytestmark = pytest.mark.integration

FILING = "amendment-1"


@pytest.fixture
async def jobs(desk: Desk) -> AsyncGenerator[JobDesk]:
    async with open_job_desk(desk) as job_desk:
        yield job_desk


async def claim(jobs: JobDesk, job: str) -> PostgresJobRecord:
    job_id = UUID(job.removeprefix("/jobs/"))
    async with jobs.worker_engine.begin() as conn:
        claimed = await change_state(conn, job_id, "running", claim_id=uuid4())
    return PostgresJobRecord(jobs.worker_engine, claimed, jobs.limits)


async def put_back(jobs: JobDesk, job: str) -> None:
    job_id = UUID(job.removeprefix("/jobs/"))
    async with jobs.worker_engine.begin() as conn:
        await change_state(conn, job_id, "queued", reason="a test")


async def test_no_other_job_sees_a_note(jobs: JobDesk) -> None:
    await jobs.add_loan("other-loan")
    first = await jobs.started()
    record = await claim(jobs, first)
    await record.save_note(FILING, NewNote(key="read", text="Mine"))
    other = await claim(jobs, await jobs.started("other-loan"))
    assert await other.notes() == []
    await other.save_note(FILING, NewNote(key="read", text="The other loan's"))
    await jobs.post(f"{first}/cancel")
    later = await claim(jobs, await jobs.started(LOAN))
    assert await later.notes() == []
    assert [note.text for note in await record.notes()] == ["Mine"]
    assert [note.text for note in await other.notes()] == ["The other loan's"]


async def test_the_next_run_has_the_notes_and_the_last_one_cant_write_any_more(
    jobs: JobDesk,
) -> None:
    job = await jobs.started()
    old = await claim(jobs, job)
    await old.save_note(FILING, NewNote(key="read", text="One"))
    await put_back(jobs, job)
    new = await claim(jobs, job)
    with pytest.raises(LeaseLost):
        await old.save_note(FILING, NewNote(key="read", text="Too late"))
    await new.save_note("amendment-2", NewNote(key="read", text="Two"))
    assert [(n.key, n.document_id, n.text) for n in await new.notes()] == [
        ("read", "amendment-2", "Two")
    ]


async def test_two_notes_at_once_dont_both_get_the_last_place(jobs: JobDesk) -> None:
    record = await claim(jobs, await jobs.started())
    for number in range(MOST_NOTES - 1):
        await record.save_note(FILING, NewNote(key=f"n{number}", text="x"))
    done = await asyncio.gather(
        *(record.save_note(FILING, NewNote(key=key, text="x")) for key in "abcd"),
        return_exceptions=True,
    )
    assert sorted(type(each).__name__ for each in done) == [*["CannotNote"] * 3, "NoneType"]
    assert isinstance(next(each for each in done if each), CannotNote)
    assert len(await record.notes()) == MOST_NOTES
