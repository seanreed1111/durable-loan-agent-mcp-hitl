"""Runs a job: claims it, has the agent go through the filings, and says how it ended.

For now a job is one attempt over all filings, so one that is resumed starts at the first filing
again. A worker that is told to stop puts its job back in the queue. A worker that is killed can't,
and its job stays ``running`` until somebody cancels it. Phase 5 changes both.
"""

import asyncio
import contextlib
from collections.abc import Callable
from uuid import UUID

import structlog
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from loan_desk.agent.runner import AgentStopped, OutOfCredit
from loan_desk.jobs.events import add_event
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
from loan_desk.settings import ModelSource

logger = structlog.get_logger()

LOOK_EVERY_SECONDS = 1.0  # how soon the worker notices that its job was cancelled


class JobWorker:
    """It has no rights on the loan book. The agent and ``books`` go through the servers."""

    def __init__(
        self,
        engine: AsyncEngine,
        queue: JobQueue,
        agent: AgentRunner,
        books: Callable[[Job], JobBook],
        limits: SpendLimits,
        model_source: ModelSource,
    ) -> None:
        self._engine = engine
        self._queue = queue
        self._agent = agent
        self._books = books
        self._limits = limits
        self._model_source: ModelSource = model_source

    async def run(self, job_id: UUID) -> None:
        try:
            async with self._engine.begin() as conn:
                job = await change_state(conn, job_id, "running")
        except MoveRefused as refused:  # cancelled while it was in the queue
            logger.info("job_not_run", job_id=str(job_id), state=refused.was)
            return
        log = logger.bind(job_id=str(job_id), loan_id=job.loan_id)
        log.info("job_started", attempt=job.attempts + 1)
        try:
            await self._run_and_finish(job)
        except LeaseLost:
            # The agent may have proposed something between the cancel and its own end.
            async with self._engine.begin() as conn:
                await self._queue.put_withdrawal(conn, job_id)
            log.info("agent_stopped", reason="the job was cancelled")
        except asyncio.CancelledError:
            with contextlib.suppress(LeaseLost):
                async with self._engine.begin() as conn:
                    await change_state(
                        conn, job_id, "queued", epoch=job.lease_epoch, reason="the worker stopped"
                    )
                    await self._queue.put_run(conn, job_id)
                log.info("job_put_back", reason="the worker stopped")
            raise
        else:
            async with self._engine.connect() as conn:
                job = await find_job(conn, job_id)
            log.info("job_left", state=job.state, waiting_for=job.waiting_for, problem=job.problem)

    async def withdraw(self, job_id: UUID) -> None:
        """Take back what a cancelled job proposed and nobody has decided on. Safe to repeat."""
        async with self._engine.connect() as conn:
            job = await find_job(conn, job_id)
        if job.state != "cancelled":
            return
        withdrawn = await _withdraw_undecided(self._books(job), job)
        if withdrawn:
            async with self._engine.begin() as conn:
                await lock_job(conn, job_id)
                await add_event(conn, job_id, "proposals_withdrawn", document_ids=withdrawn)
        logger.info("proposals_withdrawn", job_id=str(job_id), document_ids=withdrawn)

    async def _run_and_finish(self, job: Job) -> None:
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
            to, problem = "failed", f"{type(error).__name__}: {error}"
            logger.exception("job_failed", job_id=str(job.job_id))
        async with self._engine.begin() as conn:
            await change_state(
                conn,
                job.job_id,
                to,
                epoch=job.lease_epoch,
                waiting_for=waiting_for,
                problem=problem,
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
        async with self._engine.connect() as conn:
            await self._limits.check(conn, job.job_id)
            left = await self._limits.left(conn, job.job_id, self._model_source)
        return await self._agent.run(
            typed_actor(job.started_by_name),
            job.job_id,
            job.loan_id,
            log=_JobLog(self._engine, job, self._limits, self._model_source),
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

    def __init__(
        self, engine: AsyncEngine, job: Job, limits: SpendLimits, source: ModelSource
    ) -> None:
        self._engine = engine
        self._job = job
        self._limits = limits
        self._source: ModelSource = source

    async def filing_started(self, document_id: str) -> None:
        async with self._engine.begin() as conn:
            await lock_job(conn, self._job.job_id, epoch=self._job.lease_epoch)
            await add_event(conn, self._job.job_id, "filing_started", document_id=document_id)

    async def filing_submitted(self, change_set: ChangeSet) -> None:
        async with self._engine.begin() as conn:
            await lock_job(conn, self._job.job_id, epoch=self._job.lease_epoch)
            await add_event(
                conn,
                self._job.job_id,
                "filing_submitted",
                document_id=change_set.document_id,
                change_set_id=str(change_set.change_set_id),
                changes=len(change_set.lines),
            )

    async def model_used(self, use: ModelUse) -> None:
        # Written down first, and also for a job that was cancelled: it has been used.
        async with self._engine.begin() as conn:
            await record_use(conn, self._job.job_id, self._job.attempts + 1, self._source, use)
        if self._source in self._limits.counted_sources:
            async with self._engine.connect() as conn:
                await self._limits.check(conn, self._job.job_id)


async def _withdraw_undecided(book: JobBook, job: Job) -> list[str]:
    """Latest filing first: a proposal can't be taken back while a later one builds on it."""
    actor = typed_actor(job.started_by_name)
    undecided = [
        change_set
        for change_set in await book.get_change_sets(job.loan_id)
        if change_set.job_id == job.job_id and change_set.status in ("draft", "pending")
    ]
    withdrawn: list[str] = []
    for change_set in sorted(undecided, key=lambda s: s.document_order, reverse=True):
        try:
            await book.withdraw_change_set(actor, job.job_id, job.loan_id, change_set.document_id)
        except Refused as refused:
            if refused.code != "not_pending":  # a person decided on it in the meantime
                raise
        else:
            withdrawn.append(change_set.document_id)
    return withdrawn[::-1]
