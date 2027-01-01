"""An approver's decision on its way to the loan book, and back to the job.

Three things happen one after the other: the decision is stored here, the loan book checks it and
writes the terms, and the job hears of it. The first and the last are in this database, and the
loan book is another program. So any of them can be the last thing that the job API did before it
died. ``Deliverer`` then does the rest: it asks the loan book again, which gives the first result
back if it had recorded the decision already.

The worker can be at work on the job in that very moment, and about to leave it as waiting for an
approver. So both sides lock the job's row first. Whoever comes second sees what the other one did:
this side finds the job waiting and puts it back in the queue, or the worker finds that somebody
decided since its run began, and looks at the loan book once more.
"""

import asyncio
import datetime as dt
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal
from uuid import UUID

import structlog
from pydantic import BaseModel, ConfigDict
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from loan_desk.auth.verifier import KeycloakRefuses, KeycloakUnreachable
from loan_desk.jobs.events import add_event
from loan_desk.jobs.faults import Faults
from loan_desk.jobs.states import Job, change_state, lock_job, storable
from loan_desk.loanbook.models import Actor, ChangeSet, Decision, DecisionResult, Refused
from loan_desk.loanbook.service import decision_sha256_of
from loan_desk.mcp_client import ToolCallFailed
from loan_desk.ports import ApprovalBook, JobQueue, RoleMissing, SignInNeeded

logger = structlog.get_logger()

LOOKS_EVERY_SECONDS = 5.0
# Whoever stored a decision delivers it too, and is given this long before somebody else tries.
LEFT_ALONE_FOR = dt.timedelta(seconds=15)
# For a loan book that answers with an error that isn't one of its rules. One that doesn't answer,
# or a sign-in that has ended, can take as long as it likes.
GIVES_UP_AFTER = dt.timedelta(minutes=10)

# The decision stays stored, and is delivered later.
NOT_YET = (KeycloakRefuses, KeycloakUnreachable, SignInNeeded, ToolCallFailed)


class StoredDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    decision_id: UUID
    loan_id: str
    document_id: str
    change_set_id: UUID
    job_id: UUID | None
    subject: str
    name: str
    session_key: str
    decision: Decision
    stored_at: dt.datetime
    outcome: Literal["recorded", "refused"] | None
    problem: str | None

    @property
    def person(self) -> Actor:
        return Actor(subject=self.subject, name=self.name, client_id="desk-web")


async def store(
    engine: AsyncEngine, person: Actor, session_key: str, change_set: ChangeSet, decision: Decision
) -> StoredDecision:
    """Keep what this person has decided. The same form sent twice is one decision.

    Raises Refused if the job has ended: what it proposed is taken back, or has to be looked at
    again once the job goes on.
    """
    sha256 = decision_sha256_of(decision)
    async with engine.begin() as conn:
        job = await lock_job_of(conn, change_set)
        await conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended('desk decision ' || :id, 0))"),
            {"id": str(change_set.change_set_id)},
        )
        rows = await conn.execute(
            text(
                """
                SELECT *, decision_sha256 = :sha256 AS is_the_same FROM desk.decisions
                WHERE change_set_id = :change_set_id AND subject = :subject
                  AND outcome IS DISTINCT FROM 'refused'
                ORDER BY stored_at DESC LIMIT 1
                """
            ),
            {
                "change_set_id": change_set.change_set_id,
                "subject": person.subject,
                "sha256": sha256,
            },
        )
        earlier = rows.mappings().one_or_none()
        if earlier is not None and earlier["is_the_same"]:
            return _stored(earlier)
        if earlier is not None and earlier["outcome"] is None:
            raise Refused(
                "already_decided", "You have decided on this already. It is still being recorded."
            )
        check_job_goes_on(job)
        rows = await conn.execute(
            text(
                """
                INSERT INTO desk.decisions
                  (decision_id, loan_id, document_id, change_set_id, job_id, subject, name,
                   session_key, decision, decision_sha256)
                VALUES (uuidv7(), :loan_id, :document_id, :change_set_id, :job_id, :subject, :name,
                        :session_key, CAST(:decision AS jsonb), :sha256)
                RETURNING *
                """
            ),
            {
                **change_set.model_dump(include={"loan_id", "document_id", "change_set_id"}),
                "job_id": job and job.job_id,
                "subject": person.subject,
                "name": person.name,
                "session_key": session_key,
                "decision": decision.model_dump_json(),
                "sha256": sha256,
            },
        )
        return _stored(rows.mappings().one())


async def lock_job_of(conn: AsyncConnection, change_set: ChangeSet) -> Job | None:
    """The job that proposed this. Anybody can use a job's id for a proposal, so it has to be of
    the person who started the job. None for one that the desk doesn't know, as of `desk demo`."""
    started_by = await conn.scalar(
        text("SELECT started_by FROM desk.jobs WHERE job_id = :job_id"),
        {"job_id": change_set.job_id},
    )
    if started_by != change_set.proposed_by:
        return None
    return await lock_job(conn, change_set.job_id)


def check_job_goes_on(job: Job | None) -> None:
    if job is not None and job.state == "cancelled":
        raise Refused("job_ended", "The job that proposed this was cancelled.")
    if job is not None and job.state == "failed":
        raise Refused(
            "job_ended",
            f"The job that proposed this has failed. {job.started_by_name} has to resume it first.",
        )


def _stored(row: RowMapping) -> StoredDecision:
    fields: dict[str, Any] = {name: row[name] for name in StoredDecision.model_fields}
    return StoredDecision.model_validate(fields)


async def deliver(
    engine: AsyncEngine,
    queue: JobQueue,
    stored: StoredDecision,
    book: ApprovalBook,
    *,
    faults: Faults | None = None,
) -> DecisionResult:
    """Ask the loan book, and then tell the job. Safe to repeat.

    Raises Refused or RoleMissing, and then the decision is done with. Raises one of NOT_YET if it
    has to be tried again.
    """
    decision = stored.decision.model_copy(update={"stored_at": stored.stored_at})
    try:
        result = await book.decide_change_set(stored.person, decision)
    except (Refused, RoleMissing) as refused:
        await _settle(engine, queue, stored, str(refused))
        raise
    except NOT_YET as error:
        age = dt.datetime.now(dt.UTC) - stored.stored_at
        if type(error) is ToolCallFailed and age > GIVES_UP_AFTER:
            await _settle(engine, queue, stored, str(error))
        else:
            await note_problem(engine, stored, str(error))
        raise
    if faults:
        await faults.hold("after_decision", stored.document_id, job_id=stored.job_id)
    await _settle(engine, queue, stored, result)
    return result


async def _settle(
    engine: AsyncEngine, queue: JobQueue, stored: StoredDecision, answer: DecisionResult | str
) -> None:
    """``answer`` is the loan book's, or why there is none. The job goes on in the same
    transaction, if there is something for it to do."""
    async with engine.begin() as conn:
        job = None if stored.job_id is None else await lock_job(conn, stored.job_id)
        is_new = await conn.scalar(
            text(
                """
                UPDATE desk.decisions
                SET outcome = :outcome, problem = :problem, settled_at = clock_timestamp()
                WHERE decision_id = :id AND outcome IS NULL RETURNING true
                """
            ),
            {
                "id": stored.decision_id,
                "outcome": "refused" if isinstance(answer, str) else "recorded",
                "problem": storable(answer) if isinstance(answer, str) else None,
            },
        )
        if not is_new or job is None or isinstance(answer, str):
            return
        statuses = [line.status for line in answer.lines]
        await add_event(
            conn,
            job.job_id,
            "filing_decided",
            document_id=stored.document_id,
            change_set_id=str(stored.change_set_id),
            decided_by=answer.decided_by_name,
            written=statuses.count("applied"),
            rejected=statuses.count("rejected"),
            out_of_date=statuses.count("stale"),
        )
        has_work = bool(answer.filings_to_redo) or not answer.filings_undecided
        if job.state == "waiting_for_person" and "approval" in job.waiting_for and has_work:
            await change_state(conn, job.job_id, "queued", reason="a person has decided")
            await queue.put_run(conn, job.job_id)
    logger.info(
        "decision_recorded",
        job_id=str(stored.job_id),
        document_id=stored.document_id,
        subject=stored.subject,
    )


async def note_problem(engine: AsyncEngine, stored: StoredDecision, problem: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE desk.decisions SET problem = :problem "
                "WHERE decision_id = :id AND outcome IS NULL"
            ),
            {"id": stored.decision_id, "problem": storable(problem)},
        )
    if problem != stored.problem:
        logger.warning("decision_waits", document_id=stored.document_id, problem=problem)


async def last_refusal(engine: AsyncEngine, change_set_id: UUID, subject: str) -> str | None:
    """Why this person's last decision on a proposal wasn't recorded."""
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                """
                SELECT outcome, problem FROM desk.decisions
                WHERE change_set_id = :change_set_id AND subject = :subject
                ORDER BY stored_at DESC LIMIT 1
                """
            ),
            {"change_set_id": change_set_id, "subject": subject},
        )
        last = rows.one_or_none()
    return last.problem if last is not None and last.outcome == "refused" else None


async def has_decision_since(conn: AsyncConnection, job_id: UUID, moment: dt.datetime) -> bool:
    """Only for a caller that has locked the job's row."""
    return bool(
        await conn.scalar(
            text(
                """
                SELECT EXISTS (SELECT FROM desk.decisions
                               WHERE job_id = :job_id AND outcome = 'recorded'
                                 AND settled_at > :moment)
                """
            ),
            {"job_id": job_id, "moment": moment},
        )
    )


async def on_their_way(
    engine: AsyncEngine,
    *,
    change_set_id: UUID | None = None,
    older_than: dt.timedelta = dt.timedelta(0),
) -> Sequence[StoredDecision]:
    """The decisions that the loan book hasn't answered yet, oldest first."""
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                """
                SELECT * FROM desk.decisions
                WHERE outcome IS NULL AND stored_at <= clock_timestamp() - :older_than
                  AND (CAST(:change_set_id AS uuid) IS NULL OR change_set_id = :change_set_id)
                ORDER BY stored_at
                """
            ),
            {"older_than": older_than, "change_set_id": change_set_id},
        )
        return [_stored(row) for row in rows.mappings()]


class Deliverer:
    """Finishes what a job API that died, or couldn't reach the loan book, has left. Many of these
    can run at once."""

    def __init__(
        self,
        engine: AsyncEngine,
        queue: JobQueue,
        books: Callable[[StoredDecision], Awaitable[ApprovalBook]],
        *,
        every: float = LOOKS_EVERY_SECONDS,
        left_alone_for: dt.timedelta = LEFT_ALONE_FOR,
    ) -> None:
        """``books`` gives the loan book with the sign-in of whoever decided. It raises SignInNeeded
        if they have none any more. Then the decision waits until they are back."""
        self._engine = engine
        self._queue = queue
        self._books = books
        self._every = every
        self._left_alone_for = left_alone_for

    async def run_forever(self) -> None:
        while True:
            try:
                await self.deliver_all()
            except Exception:  # Postgres may be away. Whatever it is, the next look may work.
                logger.warning("cannot_look_for_decisions", tries_again=True, exc_info=True)
            await asyncio.sleep(self._every)

    async def deliver_all(self) -> None:
        for stored in await on_their_way(self._engine, older_than=self._left_alone_for):
            try:
                try:
                    book = await self._books(stored)
                except SignInNeeded as needed:
                    await note_problem(self._engine, stored, str(needed))
                    continue
                await deliver(self._engine, self._queue, stored, book)
            except (Refused, RoleMissing) as refused:
                logger.info("decision_refused", problem=str(refused))
            except NOT_YET:
                continue  # it has been noted
            except Exception:  # one that can't be delivered mustn't keep the others waiting
                logger.warning("cannot_deliver_decision", exc_info=True)
