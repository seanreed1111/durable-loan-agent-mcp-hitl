"""Runs a job: claims it, has the agent go through the filings, and says how it ended.

For now a job is one attempt over all filings, so one that is resumed starts at the first filing
again. A worker that is told to stop puts its job back in the queue. A worker that is killed can't,
nor can one that finds no Postgres for over a minute, and then the job stays as it is until somebody
cancels it. Phase 5 changes both.
"""

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from loan_desk.agent.runner import AgentStopped, OutOfCredit
from loan_desk.jobs.events import EventKind, add_event
from loan_desk.jobs.spend import SpendLimitReached, SpendLimits, record_use
from loan_desk.jobs.states import (
    Job,
    JobState,
    LeaseLost,
    MoveRefused,
    WaitingFor,
    change_state,
    find_job,
    lock_job,
)
from loan_desk.loanbook.models import ChangeSet, Refused
from loan_desk.mcp_client import ToolCallFailed
from loan_desk.mcp_servers.identity import typed_actor
from loan_desk.ports import AgentReport, AgentRunner, JobBook, JobQueue, ModelUse

logger = structlog.get_logger()

LOOK_EVERY_SECONDS = 1.0  # how soon the worker notices that its job was cancelled
WRITE_AGAIN_FOR_SECONDS = 60


class JobWorker:
    """It has no rights on the loan book. The agent and ``books`` go through the servers."""

    def __init__(
        self,
        engine: AsyncEngine,
        queue: JobQueue,
        agent: AgentRunner,
        books: Callable[[Job], JobBook],
        limits: SpendLimits,
    ) -> None:
        self._engine = engine
        self._queue = queue
        self._agent = agent
        self._books = books
        self._limits = limits

    async def run(self, job_id: UUID) -> None:
        log = logger.bind(job_id=str(job_id))
        job: Job | None = None
        try:
            job = await self._claim(job_id)
            if job is None:
                return
            log = log.bind(loan_id=job.loan_id)
            log.info("job_started", attempt=job.attempts + 1)
            now = await self._run_and_finish(job)
        except LeaseLost as lost:
            await self._withdraw_later(job_id)
            log.info("agent_stopped", reason=str(lost))
        except asyncio.CancelledError:
            epoch = job.lease_epoch if job else None
            try:
                await _write(self._engine, lambda conn: self._put_back(conn, job_id, epoch))
                log.info("job_put_back", reason="the worker stopped")
            except LeaseLost:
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
            async for document_id in _withdraw_undecided(self._books(job), job):
                withdrawn.insert(0, document_id)  # in filing order
        except asyncio.CancelledError:  # the worker has to stop, so the next one does the rest
            await self._withdraw_later(job_id)
            raise
        finally:  # also when the rest has to wait for another try
            if withdrawn:
                await _write(self._engine, lambda conn: _add_withdrawn(conn, job_id, withdrawn))
                logger.info("proposals_withdrawn", job_id=str(job_id), document_ids=withdrawn)

    async def _claim(self, job_id: UUID) -> Job | None:
        has_tried = False

        async def claim(conn: AsyncConnection) -> Job:
            nonlocal has_tried
            is_first_try, has_tried = not has_tried, True
            try:
                return await change_state(conn, job_id, "running")
            except MoveRefused as refused:
                if refused.was == "running" and not is_first_try:
                    # The first try did work, and only its answer got lost. A queued job has one
                    # queue entry, so nobody else can have claimed it.
                    return await find_job(conn, job_id)
                raise

        try:
            return await _write(self._engine, claim)
        except MoveRefused as refused:  # cancelled while it was in the queue
            logger.info("job_not_run", job_id=str(job_id), state=refused.was)
            return None

    async def _put_back(self, conn: AsyncConnection, job_id: UUID, epoch: int | None) -> None:
        """Without an ``epoch``, the worker had to stop before it knew whether its claim worked."""
        now = await lock_job(conn, job_id, epoch=epoch)
        if now.state == "running":
            await change_state(conn, job_id, "queued", epoch=epoch, reason="the worker stopped")
        elif now.state != "queued":  # cancelled while it was in the queue
            return
        await self._queue.put_run(conn, job_id)

    async def _withdraw_later(self, job_id: UUID) -> None:
        """The agent may have proposed something between the cancel and its own end."""
        await _write(self._engine, lambda conn: self._queue.put_withdrawal(conn, job_id))

    async def _run_and_finish(self, job: Job) -> Job:
        to: JobState = "waiting_for_person"
        waiting_for: tuple[WaitingFor, ...] = ()
        problem: str | None = None
        try:
            report = await self._run_while_ours(job)
            if any(change_set.status == "pending" for change_set in report.change_sets):
                waiting_for = ("approval",)
            else:
                to = "succeeded"
        except LeaseLost:
            raise
        except (SpendLimitReached, OutOfCredit) as limit:
            waiting_for, problem = ("spend_limit",), str(limit)
        except (AgentStopped, ToolCallFailed) as error:
            to, problem = "failed", str(error)
        except Exception as error:
            # Whatever it was, it ended this attempt. The person sees the reason and can resume.
            what = error.orig if isinstance(error, DBAPIError) else error  # without the SQL
            to, problem = "failed", f"{type(error).__name__}: {what}"
            logger.exception("job_failed", job_id=str(job.job_id))
        return await _write(
            self._engine,
            lambda conn: change_state(
                conn,
                job.job_id,
                to,
                epoch=job.lease_epoch,
                waiting_for=waiting_for,
                problem=problem,
            ),
        )

    async def _run_while_ours(self, job: Job) -> AgentReport:
        """Run the agent, and stop it as soon as the job isn't this worker's any more."""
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

    async def _run_agent(self, job: Job) -> AgentReport:
        left = await _write(self._engine, lambda conn: self._limits.check(conn, job.job_id))
        return await self._agent.run(
            typed_actor(job.started_by_name),
            job.job_id,
            job.loan_id,
            log=_JobLog(self._engine, job, self._limits),
            max_usd=left,
        )

    async def _until_lost(self, job: Job) -> AgentReport:
        """Only ever ends by raising LeaseLost."""
        while True:
            await asyncio.sleep(LOOK_EVERY_SECONDS)
            try:
                async with self._engine.connect() as conn:
                    now = await find_job(conn, job.job_id)
            except DBAPIError:  # the next look may work, and if not, the agent's own writes fail
                logger.warning("cannot_look_at_job", job_id=str(job.job_id), exc_info=True)
                continue
            if now.state != "running" or now.lease_epoch != job.lease_epoch:
                raise LeaseLost(f"The job is {now.state} now.")


class _JobLog:
    """A RunLog that writes to the job, and stops the run at a limit or once the job is lost."""

    def __init__(self, engine: AsyncEngine, job: Job, limits: SpendLimits) -> None:
        self._engine = engine
        self._job = job
        self._limits = limits

    async def filing_started(self, document_id: str) -> None:
        await self._add("filing_started", document_id=document_id)

    async def filing_submitted(self, change_set: ChangeSet) -> None:
        await self._add(
            "filing_submitted",
            document_id=change_set.document_id,
            change_set_id=str(change_set.change_set_id),
            changes=len(change_set.lines),
        )

    async def model_used(self, use: ModelUse) -> None:
        job_id, attempt = self._job.job_id, self._job.attempts + 1
        # Written down first, and also for a job that was cancelled: it has been used.
        await _write(
            self._engine,
            lambda conn: record_use(conn, job_id, attempt, self._limits.model_source, use),
        )
        await _write(self._engine, lambda conn: self._limits.check(conn, job_id))

    async def _add(self, kind: EventKind, **details: Any) -> None:
        async def add(conn: AsyncConnection) -> None:
            await lock_job(conn, self._job.job_id, epoch=self._job.lease_epoch)
            await add_event(conn, self._job.job_id, kind, **details)

        await _write(self._engine, add)


async def _write[T](engine: AsyncEngine, change: Callable[[AsyncConnection], Awaitable[T]]) -> T:
    """One transaction, tried again for a while if Postgres is away. Nobody else knows how the job
    has to go on."""
    deadline = time.monotonic() + WRITE_AGAIN_FOR_SECONDS
    while True:
        try:
            async with engine.begin() as conn:
                return await change(conn)
        except (OperationalError, InterfaceError):
            if time.monotonic() > deadline:
                raise
            logger.warning("write_failed", tries_again=True, exc_info=True)
            await asyncio.sleep(1)


async def _add_withdrawn(conn: AsyncConnection, job_id: UUID, document_ids: list[str]) -> None:
    await lock_job(conn, job_id)
    await add_event(conn, job_id, "proposals_withdrawn", document_ids=document_ids)


async def _withdraw_undecided(book: JobBook, job: Job) -> AsyncIterator[str]:
    """Gives each filing whose proposal it took back. The latest filing goes first, because a
    proposal can't be taken back while a later one builds on it."""
    actor = typed_actor(job.started_by_name)
    undecided = [
        change_set
        for change_set in await book.get_change_sets(job.loan_id)
        if change_set.job_id == job.job_id and change_set.status in ("draft", "pending")
    ]
    for change_set in sorted(undecided, key=lambda s: s.document_order, reverse=True):
        try:
            await book.withdraw_change_set(actor, job.job_id, job.loan_id, change_set.document_id)
        except Refused as refused:
            if refused.code != "not_pending":  # a person decided on it in the meantime
                raise
        else:
            yield change_set.document_id
