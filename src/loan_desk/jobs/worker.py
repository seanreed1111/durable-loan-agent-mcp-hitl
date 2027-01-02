"""Runs a job: claims it, has the agent go through the filings, and says how it ended.

Progress is saved after each filing, so a job that comes back starts at the first filing that isn't
done. A worker that is told to stop puts its job back in the queue. One that is killed can't, and
nor can one that finds no Postgres for over a minute. Then the reconciler of another worker does.
"""

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import structlog
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from loan_desk.agent.runner import AgentStopped, OutOfCredit
from loan_desk.auth.verifier import KeycloakRefuses, KeycloakUnreachable
from loan_desk.jobs.decisions import has_decision_since
from loan_desk.jobs.events import add_event, events_after
from loan_desk.jobs.faults import Faults
from loan_desk.jobs.filing_loop import MAX_ATTEMPTS, FilingLoop, Routing
from loan_desk.jobs.forms import has_answer_since
from loan_desk.jobs.sign_ins import has_signed_in_since, has_signed_out
from loan_desk.jobs.spend import SpendLimitReached, SpendLimits
from loan_desk.jobs.states import (
    CUT_SHORT_BY,
    Job,
    JobState,
    LeaseLost,
    MoveRefused,
    WaitingFor,
    change_state,
    find_job,
    jobs_without_report,
    lock_job,
)
from loan_desk.jobs.steps import PostgresJobRecord, leave_step
from loan_desk.jobs.transactions import write
from loan_desk.loanbook import rules
from loan_desk.loanbook.models import (
    Actor,
    NotWritten,
    Refused,
)
from loan_desk.mcp_client import ToolCallFailed
from loan_desk.ports import (
    AgentRunner,
    JobBook,
    JobFilings,
    JobQueue,
    JobRun,
    RoleMissing,
    SignInNeeded,
)

logger = structlog.get_logger()

_NO_TOKEN = (KeycloakRefuses, KeycloakUnreachable, RoleMissing)  # and signing in wouldn't help
LOOK_EVERY_SECONDS = 1.0  # how soon the worker notices that its job was cancelled


class JobWorker:
    """It has no rights on the loan book. The agent, ``books`` and ``filings`` go through the
    servers."""

    def __init__(
        self,
        engine: AsyncEngine,
        queue: JobQueue,
        agent: AgentRunner,
        books: Callable[[Job], JobBook],
        filings: Callable[[Job], JobFilings],
        limits: SpendLimits,
        *,
        max_attempts: int = MAX_ATTEMPTS,
        skips_checkpoints: bool = False,
        faults: Faults | None = None,
        routing: Routing | None = None,
    ) -> None:
        self._engine = engine
        self._queue = queue
        self._agent = agent
        self._books = books
        self._filings = filings
        self._limits = limits
        self._max_attempts = max_attempts
        self._skips_checkpoints = skips_checkpoints
        self._faults = faults
        self._routing = routing or Routing()

    async def run(self, job_id: UUID) -> None:
        log = logger.bind(job_id=str(job_id))
        claim_id = uuid4()
        try:
            job = await self._claim(job_id, claim_id)
            if job is None:
                return
            log = log.bind(loan_id=job.loan_id)
            log.info("job_started", attempt=job.attempts + 1)
            now = await self._run_and_finish(job)
        except LeaseLost as lost:
            await self._withdraw_later(job_id)
            log.info("agent_stopped", reason=str(lost))
        except asyncio.CancelledError:
            if await write(self._engine, lambda conn: self._put_back(conn, job_id, claim_id)):
                log.info("job_put_back", reason="the worker stopped")
            else:
                await self._withdraw_later(job_id)
            raise
        else:
            log.info("job_left", state=now.state, waiting_for=now.waiting_for, problem=now.problem)

    async def withdraw(self, job_id: UUID) -> None:
        """Take back what a cancelled job proposed and nobody has decided on. Safe to repeat."""
        withdrawn: list[str] = []
        try:
            async with self._engine.connect() as conn:
                job = await find_job(conn, job_id)
            if job.state != "cancelled":
                return
            book = self._books(job)
            # From then on, an agent that is still at it can't propose anything more.
            person = job.person
            await book.start_run(person, job_id, job.loan_id, job.lease_epoch)
            async for document_id in _withdraw_undecided(book, job, person):
                withdrawn.insert(0, document_id)  # in filing order
        except (*_NO_TOKEN, SignInNeeded, ToolCallFailed) as error:
            problem = str(error)
            await self._note_withdrawn(job_id, withdrawn)
            # Last, because this is how the next sign-in of the person knows that there is more.
            await write(self._engine, lambda conn: _add_still_open(conn, job_id, problem))
            raise  # so that the queue tries again
        except asyncio.CancelledError:  # the worker has to stop, so the next one does the rest
            await self._withdraw_later(job_id)
            raise
        finally:  # also when the rest has to wait for another try
            await self._note_withdrawn(job_id, withdrawn)

    async def _note_withdrawn(self, job_id: UUID, document_ids: list[str]) -> None:
        if not document_ids:
            return
        withdrawn = list(document_ids)
        document_ids.clear()  # so that nothing is noted twice
        await write(self._engine, lambda conn: _add_withdrawn(conn, job_id, withdrawn))
        logger.info("proposals_withdrawn", job_id=str(job_id), document_ids=withdrawn)

    async def _claim(self, job_id: UUID, claim_id: UUID) -> Job | None:
        async def claim(conn: AsyncConnection) -> Job:
            now = await lock_job(conn, job_id)
            if now.state == "running" and now.claim_id == claim_id:
                return now  # an earlier try did work, and only its answer got lost
            return await change_state(conn, job_id, "running", claim_id=claim_id)

        try:
            return await write(self._engine, claim)
        except MoveRefused as refused:  # cancelled, or another worker has it
            logger.info("job_not_run", job_id=str(job_id), state=refused.was)
            return None

    async def _put_back(self, conn: AsyncConnection, job_id: UUID, claim_id: UUID) -> bool:
        """Not if the job isn't this worker's any more. The worker may also have to stop before it
        knows whether its claim worked, and then the job can still be in the queue."""
        now = await lock_job(conn, job_id)
        if now.state == "running" and now.claim_id == claim_id:
            await leave_step(conn, job_id, uses_up_try=False)
            await change_state(conn, job_id, "queued", reason="the worker stopped")
        elif now.state != "queued":
            return False
        await self._queue.put_run(conn, job_id)
        return True

    async def _withdraw_later(self, job_id: UUID) -> None:
        """The agent may have proposed something between the cancel and its own end."""
        await write(self._engine, lambda conn: self._queue.put_withdrawal(conn, job_id))

    async def _run_and_finish(self, job: Job) -> Job:
        to: JobState = "waiting_for_person"
        waiting_for: tuple[WaitingFor, ...] = ()
        problem: str | None = None
        details: dict[str, Any] = {}
        try:
            outcome = await self._run_while_ours(job)
            if outcome.waiting_for:
                waiting_for = outcome.waiting_for
            else:
                to = "succeeded"
                if outcome.not_written:
                    details["not_written"] = [each.model_dump() for each in outcome.not_written]
        except LeaseLost:
            raise
        except (SpendLimitReached, OutOfCredit) as limit:
            waiting_for, problem = ("spend_limit",), str(limit)
        except SignInNeeded as ended:
            waiting_for, problem = ("sign_in",), str(ended)
        except (*_NO_TOKEN, AgentStopped, ToolCallFailed) as error:
            to, problem = "failed", str(error)
        except Exception as error:
            # Whatever it was, it ended this attempt. The person sees the reason and can resume.
            what = error.orig if isinstance(error, DBAPIError) else error  # without the SQL
            to, problem = "failed", f"{type(error).__name__}: {what}"
            logger.exception("job_failed", job_id=str(job.job_id))

        async def leave(conn: AsyncConnection) -> Job:
            now = await lock_job(conn, job.job_id)
            may_go_on = bool({"sign_in", "approval", "question"}.intersection(waiting_for))
            has_moved = now.state == to or (may_go_on and now.state == "queued")
            if now.lease_epoch == job.lease_epoch and has_moved:
                return now  # an earlier try did work, and only its answer got lost
            is_cut_short = not CUT_SHORT_BY.isdisjoint(waiting_for)
            await leave_step(conn, job.job_id, uses_up_try=not is_cut_short)
            # Since the run began, and maybe after it had last looked. Nobody would come again.
            reason, since = None, job.updated_at
            if "sign_in" in waiting_for and await has_signed_in_since(conn, job.started_by, since):
                reason = "signed in again"
            if "approval" in waiting_for and await has_decision_since(conn, job.loan_id, since):
                reason = "a person has decided meanwhile"
            if "question" in waiting_for and await has_answer_since(conn, job.job_id, since):
                reason = "a person has answered meanwhile"
            if reason:
                queued = await change_state(
                    conn, job.job_id, "queued", epoch=job.lease_epoch, reason=reason
                )
                await self._queue.put_run(conn, job.job_id)
                return queued
            return await change_state(
                conn,
                job.job_id,
                to,
                epoch=job.lease_epoch,
                waiting_for=waiting_for,
                problem=problem,
                **details,
            )

        return await write(self._engine, leave)

    async def _run_while_ours(self, job: Job) -> "_Outcome":
        """Run the agent, and stop it as soon as it mustn't go on."""
        agent = asyncio.create_task(self._run_agent(job))
        lost = asyncio.create_task(self._until_lost(job))
        try:
            await asyncio.wait({agent, lost}, return_when=asyncio.FIRST_COMPLETED)
            return lost.result() if lost.done() else agent.result()
        finally:
            for task in (agent, lost):
                task.cancel()
            # Closes Claude Code, and kills it if it is still there after a few seconds.
            await asyncio.gather(agent, lost, return_exceptions=True)

    async def _run_agent(self, job: Job) -> "_Outcome":
        run = JobRun(job.person, job.job_id, job.loan_id, job.lease_epoch)
        book = self._books(job)
        await book.start_run(run.actor, run.job_id, run.loan_id, run.epoch)
        loop = FilingLoop(
            self._agent,
            book,
            self._filings(job),
            PostgresJobRecord(self._engine, job, self._limits),
            max_attempts=self._max_attempts,
            skips_checkpoints=self._skips_checkpoints,
            faults=self._faults,
            routing=self._routing,
        )
        gone_through = await loop.run(run)
        waiting_for: list[WaitingFor] = []
        if any(rules.is_undecided(change_set) for change_set in gone_through.submitted):
            waiting_for.append("approval")
        if gone_through.has_open_question:
            waiting_for.append("question")
        if waiting_for:
            return _Outcome(tuple(waiting_for))
        everything = await book.get_change_sets(job.loan_id)
        async with self._engine.connect() as conn:
            reports_for = [(job.job_id, job.started_by), *await jobs_without_report(conn, job)]
        return _Outcome(not_written=rules.not_written(everything, reports_for))

    async def _until_lost(self, job: Job) -> "_Outcome":
        """Only ever ends by raising LeaseLost, or SignInNeeded if the job's person signs out."""
        while True:
            await asyncio.sleep(LOOK_EVERY_SECONDS)
            try:
                async with self._engine.connect() as conn:
                    now = await find_job(conn, job.job_id)
                    is_out = await has_signed_out(conn, job.started_by)
            except DBAPIError:  # the next look may work, and if not, the agent's own writes fail
                logger.warning("cannot_look_at_job", job_id=str(job.job_id), exc_info=True)
                continue
            if now.state != "running" or now.lease_epoch != job.lease_epoch:
                raise LeaseLost(f"The job is {now.state} now.")
            if is_out:  # its tokens would still be good for up to half an hour
                raise SignInNeeded(f"{job.started_by_name} has signed out.")


@dataclass(frozen=True)
class _Outcome:
    waiting_for: tuple[WaitingFor, ...] = ()
    not_written: Sequence[NotWritten] = ()  # once everything is decided


async def _add_withdrawn(conn: AsyncConnection, job_id: UUID, document_ids: list[str]) -> None:
    await lock_job(conn, job_id)
    await add_event(conn, job_id, "proposals_withdrawn", document_ids=document_ids)


async def _add_still_open(conn: AsyncConnection, job_id: UUID, problem: str) -> None:
    """Once for each problem in a row, however often the queue tries."""
    await lock_job(conn, job_id)
    *_, last = await events_after(conn, job_id)
    if (last.kind, last.details) != ("proposals_still_open", {"problem": problem}):
        await add_event(conn, job_id, "proposals_still_open", problem=problem)


async def _withdraw_undecided(book: JobBook, job: Job, person: Actor) -> AsyncIterator[str]:
    """Gives each filing whose proposal it took back. The latest filing goes first, because a
    proposal can't be taken back while a later one builds on it."""
    undecided = [
        change_set
        for change_set in await book.get_change_sets(job.loan_id)
        if change_set.job_id == job.job_id
        and change_set.proposed_by == person.subject  # anybody can use a job's id for a proposal
        and (change_set.status == "draft" or rules.is_undecided(change_set))
    ]
    for change_set in sorted(undecided, key=lambda s: s.document_order, reverse=True):
        try:
            await book.withdraw_change_set(
                person,
                job.job_id,
                job.loan_id,
                change_set.document_id,
                epoch=job.lease_epoch,
            )
        except Refused as refused:
            if refused.code != "not_pending":  # a person decided on it in the meantime
                raise
        else:
            yield change_set.document_id
