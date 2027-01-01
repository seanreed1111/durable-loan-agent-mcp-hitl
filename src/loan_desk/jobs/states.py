"""The states of a job, and the one function that moves a job from one to another.

``change_state`` locks the job's row, checks the move against ``MOVES`` and writes the event that
goes with it, all in the caller's transaction. Two programs can't both make a move that only one
may make: the second one sees the state that the first one left.
"""

import datetime as dt
from collections.abc import Collection, Sequence
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from loan_desk.jobs.events import add_event
from loan_desk.loanbook.models import Actor

JobState = Literal["queued", "running", "waiting_for_person", "succeeded", "failed", "cancelled"]
WaitingFor = Literal["approval", "question", "sign_in", "spend_limit"]

# What stops a run through no fault of the agent's. It uses up neither an attempt nor a try.
CUT_SHORT_BY: frozenset[WaitingFor] = frozenset({"sign_in", "spend_limit"})
ACTIVE: tuple[JobState, ...] = ("queued", "running", "waiting_for_person")
MOVES: frozenset[tuple[JobState, JobState]] = frozenset(
    {
        ("queued", "running"),  # a worker claims it
        ("queued", "cancelled"),
        ("running", "queued"),  # its worker is stopping, or is gone
        ("running", "waiting_for_person"),
        ("running", "succeeded"),
        ("running", "failed"),
        ("running", "cancelled"),
        ("waiting_for_person", "queued"),  # there may be something to do again
        ("waiting_for_person", "succeeded"),
        ("waiting_for_person", "cancelled"),
        ("failed", "queued"),  # resumed
        ("failed", "cancelled"),
    }
)


class NoSuchJob(Exception):
    """There is no job with this id."""


class MoveRefused(Exception):
    """The job is in a state from which it can't make this move."""

    def __init__(self, was: JobState, to: JobState) -> None:
        super().__init__(f"A job that is {was} can't become {to}.")
        self.was: JobState = was


class LeaseLost(Exception):
    """The job was cancelled or claimed again, so this worker has no more say in it."""


class Job(BaseModel):
    model_config = ConfigDict(frozen=True)

    job_id: UUID
    loan_id: str
    started_by: str
    started_by_name: str
    state: JobState
    waiting_for: tuple[WaitingFor, ...]
    problem: str | None
    attempts: int
    lease_epoch: int
    claim_id: UUID | None
    session_id: UUID | None
    created_at: dt.datetime
    updated_at: dt.datetime

    @property
    def person(self) -> Actor:
        """Whoever started it. The agent does all its work for them."""
        return Actor(subject=self.started_by, name=self.started_by_name, client_id="desk-agent")


async def find_job(conn: AsyncConnection, job_id: UUID) -> Job:
    return await _load(conn, job_id, "")


async def lock_job(conn: AsyncConnection, job_id: UUID, *, epoch: int | None = None) -> Job:
    """The job, which nobody else can change until this transaction ends.

    A worker gives the epoch of its claim. If the job has moved on since, it raises LeaseLost.
    """
    job = await _load(conn, job_id, "FOR UPDATE")
    if epoch is not None and (job.state != "running" or job.lease_epoch != epoch):
        raise LeaseLost(f"The job is {job.state} now.")
    return job


async def jobs_without_report(conn: AsyncConnection, job: Job) -> Sequence[tuple[UUID, str]]:
    """Those of the same loan that were cancelled or failed since a job last succeeded, each with
    the person who started it. What they settled is settled, and nobody has reported on it."""
    rows = await conn.execute(
        text(
            """
            SELECT ended.job_id, ended.started_by FROM desk.jobs ended
            WHERE ended.loan_id = :loan_id AND ended.state IN ('cancelled', 'failed')
              AND NOT EXISTS (
                SELECT FROM desk.jobs done
                WHERE done.loan_id = ended.loan_id AND done.state = 'succeeded'
                  AND done.updated_at > ended.created_at)
            """
        ),
        {"loan_id": job.loan_id},
    )
    return [(row.job_id, row.started_by) for row in rows]


async def _load(conn: AsyncConnection, job_id: UUID, locking: Literal["", "FOR UPDATE"]) -> Job:
    rows = await conn.execute(
        text(f"SELECT * FROM desk.jobs WHERE job_id = :job_id {locking}"), {"job_id": job_id}
    )
    row = rows.mappings().one_or_none()
    if row is None:
        raise NoSuchJob(f"There is no job {job_id}.")
    return Job.model_validate(dict(row))


async def change_state(
    conn: AsyncConnection,
    job_id: UUID,
    to: JobState,
    *,
    epoch: int | None = None,
    waiting_for: Collection[WaitingFor] = (),
    problem: str | None = None,
    claim_id: UUID | None = None,
    **details: Any,
) -> Job:
    """Make one move, with its event. ``details`` go into the event. A worker that claims the job
    gives a ``claim_id`` of its own."""
    job = await lock_job(conn, job_id, epoch=epoch)
    if (job.state, to) not in MOVES:
        raise MoveRefused(job.state, to)
    if problem is not None:
        problem = storable(problem)
    # A run that was cut short may still succeed, so it uses up no attempt.
    ended = job.state == "running" and to != "cancelled"
    is_cut_short = to == "queued" or not CUT_SHORT_BY.isdisjoint(waiting_for)
    await conn.execute(
        text(
            """
            UPDATE desk.jobs
            SET state = :to, waiting_for = :waiting_for, problem = :problem,
                attempts = attempts + :attempts, lease_epoch = lease_epoch + :epochs,
                updated_at = now()
            WHERE job_id = :job_id
            """
        ),
        {
            "job_id": job_id,
            "to": to,
            "waiting_for": sorted(waiting_for),
            "problem": problem,
            "attempts": int(ended and not is_cut_short),
            # From then on, a worker that still holds an older number is refused.
            "epochs": int(to in ("running", "cancelled")),
        },
    )
    if claim_id is not None:  # on its own, because the API's role may not write it
        await conn.execute(
            text("UPDATE desk.jobs SET claim_id = :claim_id WHERE job_id = :job_id"),
            {"job_id": job_id, "claim_id": claim_id},
        )
    if waiting_for:
        details["waiting_for"] = sorted(waiting_for)
    if problem is not None:
        details["problem"] = problem
    await add_event(conn, job_id, to, **details)
    return await find_job(conn, job_id)


def storable(words: str) -> str:
    """Words that can be the agent's. Postgres refuses half an emoji and a NUL."""
    return words.encode("utf-8", "replace").decode().replace("\0", "")


async def create_job(
    conn: AsyncConnection, person: Actor, loan_id: str, idempotency_key: str
) -> Job:
    """A new job, which starts out as queued. The caller puts it in the queue."""
    job_id = await conn.scalar(
        text(
            """
            INSERT INTO desk.jobs
              (job_id, loan_id, started_by, started_by_name, idempotency_key, state)
            VALUES (uuidv7(), :loan_id, :subject, :name, :idempotency_key, 'queued')
            RETURNING job_id
            """
        ),
        {
            "loan_id": loan_id,
            "subject": person.subject,
            "name": person.name,
            "idempotency_key": idempotency_key,
        },
    )
    await add_event(conn, job_id, "queued", started_by=person.name)
    return await find_job(conn, job_id)
