"""What a new sign-in does for the jobs of the person who signed in.

A job whose sign-in has ended waits, and goes on by itself once its person is back. That mustn't be
missed. A worker can find the sign-in ended in the same moment as the person signs in again, and
then set the job to wait for something that has just happened. So both sides lock the job's row
first. Whoever comes second sees what the other one did: the sign-in finds the job waiting, or the
worker finds that there was a sign-in since its run began.
"""

import datetime as dt
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from loan_desk.jobs.states import change_state
from loan_desk.loanbook.models import Actor
from loan_desk.ports import JobQueue


async def welcome_back(engine: AsyncEngine, queue: JobQueue, person: Actor) -> Sequence[UUID]:
    """The agent has a new sign-in of this person. Gives the jobs that go on now."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO desk.agent_sign_ins (subject, name, signed_in_at)
                VALUES (:subject, :name, clock_timestamp())
                ON CONFLICT (subject) DO UPDATE
                SET name = excluded.name, signed_in_at = excluded.signed_in_at,
                    signed_out_at = NULL
                """
            ),
            {"subject": person.subject, "name": person.name},
        )
        # The running ones too: a worker may be about to leave one of them.
        rows = await conn.execute(
            text(
                """
                SELECT job_id, state, waiting_for FROM desk.jobs
                WHERE started_by = :subject AND state IN ('running', 'waiting_for_person')
                ORDER BY job_id FOR UPDATE
                """
            ),
            {"subject": person.subject},
        )
        waiting = [r.job_id for r in rows if "sign_in" in r.waiting_for]
        for job_id in waiting:
            await change_state(conn, job_id, "queued", reason="signed in again")
            await queue.put_run(conn, job_id)
        # What a cancelled job proposed can only be taken back with its person's sign-in. A decision
        # from before the cancel can still have come in after that.
        still_open = await conn.scalars(
            text(
                """
                SELECT job_id FROM desk.jobs j
                WHERE started_by = :subject AND state = 'cancelled' AND 'proposals_still_open' = (
                  SELECT kind FROM desk.job_events e
                  WHERE e.job_id = j.job_id AND kind <> 'filing_decided'
                  ORDER BY event_no DESC LIMIT 1
                )
                """
            ),
            {"subject": person.subject},
        )
        for job_id in still_open.all():
            await queue.put_withdrawal(conn, job_id)
    return waiting


async def say_goodbye(engine: AsyncEngine, subject: str) -> None:
    """The agent has no sign-in of this person any more. A worker that is on one of their jobs
    notices within about a second, and stops its agent."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE desk.agent_sign_ins SET signed_out_at = clock_timestamp() "
                "WHERE subject = :subject"
            ),
            {"subject": subject},
        )


async def has_signed_out(conn: AsyncConnection, subject: str) -> bool:
    return bool(
        await conn.scalar(
            text(
                "SELECT signed_out_at IS NOT NULL FROM desk.agent_sign_ins WHERE subject = :subject"
            ),
            {"subject": subject},
        )
    )


async def has_signed_in_since(conn: AsyncConnection, subject: str, moment: dt.datetime) -> bool:
    """Only for a caller that has locked the row of a job of this person."""
    return bool(
        await conn.scalar(
            text("SELECT signed_in_at > :moment FROM desk.agent_sign_ins WHERE subject = :subject"),
            {"subject": subject, "moment": moment},
        )
    )


async def find_person(engine: AsyncEngine, name: str) -> Actor | None:
    """Somebody whom the agent can work for, by user name."""
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                """
                SELECT subject, name FROM desk.agent_sign_ins WHERE lower(name) = lower(:name)
                ORDER BY signed_in_at DESC LIMIT 1
                """
            ),
            {"name": name},
        )
        row = rows.one_or_none()
    return row and Actor(subject=row.subject, name=row.name, client_id="desk-agent")
