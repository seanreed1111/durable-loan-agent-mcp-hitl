"""What a person can do with a job: start it, resume it and cancel it.

Each is one transaction, and the queue entry that goes with it is part of it.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from loan_desk.jobs.forms import close_open
from loan_desk.jobs.spend import SpendLimits
from loan_desk.jobs.states import (
    ACTIVE,
    Job,
    MoveRefused,
    change_state,
    create_job,
    find_job,
    lock_job,
)
from loan_desk.jobs.steps import give_new_tries
from loan_desk.loanbook.models import Actor
from loan_desk.ports import JobQueue


class KeyReused(Exception):
    """The same idempotency key came with another request before."""


class LoanIsBusy(Exception):
    """Another job for the loan isn't finished."""

    def __init__(self, job_id: UUID, loan_id: str) -> None:
        super().__init__(f"There is already a job for {loan_id} that isn't finished.")
        self.job_id = job_id


class NotYours(Exception):
    """Only the person who started a job can do this."""


async def start_job(
    engine: AsyncEngine, queue: JobQueue, person: Actor, loan_id: str, idempotency_key: str
) -> Job:
    """A new job, or the one that this key has started before."""
    async with engine.begin() as conn:
        # Two requests with the same key, or for the same loan, go one after the other.
        await _lock(conn, f"job key {person.subject} {idempotency_key}")
        earlier = await conn.scalar(
            text(
                """
                SELECT job_id FROM desk.jobs
                WHERE started_by = :subject AND idempotency_key = :idempotency_key
                """
            ),
            {"subject": person.subject, "idempotency_key": idempotency_key},
        )
        if earlier is not None:
            job = await find_job(conn, earlier)
            if job.loan_id != loan_id:
                raise KeyReused(f"This Idempotency-Key was used before, for {job.loan_id}.")
            return job
        await _check_loan_is_free(conn, loan_id)
        job = await create_job(conn, person, loan_id, idempotency_key)
        await queue.put_run(conn, job.job_id)
        return job


async def resume_job(
    engine: AsyncEngine, queue: JobQueue, person: Actor, job_id: UUID, limits: SpendLimits
) -> Job:
    """Run a job again that failed or waits. Refused while it is over a spending limit."""
    async with engine.begin() as conn:
        # The loan first and then the job, in the same order as everywhere else.
        await _check_loan_is_free(conn, (await find_job(conn, job_id)).loan_id, besides=job_id)
        job = await lock_job(conn, job_id)
        check_is_theirs(job, person)
        if job.state not in ("failed", "waiting_for_person"):
            # A stopping worker may also queue a running job. For a person, that would start a
            # second agent beside the first.
            raise MoveRefused(job.state, "queued")
        await limits.check(conn, job_id)
        if job.state == "failed":
            await give_new_tries(conn, job_id)
        job = await change_state(conn, job_id, "queued", resumed_by=person.name)
        await queue.put_run(conn, job_id)
        return job


async def cancel_job(engine: AsyncEngine, queue: JobQueue, person: Actor, job_id: UUID) -> Job:
    """Stop a job for good.

    The worker sees it within a second or so and stops the agent. What the job proposed and nobody
    has decided on is taken back by the worker too, right after. Safe to repeat, and if the loan
    book couldn't be reached for so long that the worker gave up, that makes it try again.
    """
    async with engine.begin() as conn:
        job = await lock_job(conn, job_id)
        check_is_theirs(job, person)
        if job.state != "cancelled":
            await close_open(conn, job_id, "The job that asked it was cancelled.")
            job = await change_state(conn, job_id, "cancelled", cancelled_by=person.name)
        await queue.put_withdrawal(conn, job_id)
        return job


def check_is_theirs(job: Job, person: Actor) -> None:
    if job.started_by != person.subject:
        raise NotYours(f"{job.started_by_name} started this job, so only they can do that.")


async def _check_loan_is_free(
    conn: AsyncConnection, loan_id: str, *, besides: UUID | None = None
) -> None:
    await _lock(conn, f"loan {loan_id}")
    active = await conn.scalar(
        text(
            """
            SELECT job_id FROM desk.jobs
            WHERE loan_id = :loan_id AND state = ANY(:active)
              AND job_id IS DISTINCT FROM CAST(:besides AS uuid)
            """
        ),
        {"loan_id": loan_id, "active": list(ACTIVE), "besides": besides},
    )
    if active is not None:
        raise LoanIsBusy(active, loan_id)


async def _lock(conn: AsyncConnection, what: str) -> None:
    """Held until the transaction ends."""
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('desk ' || :what, 0))"), {"what": what}
    )
