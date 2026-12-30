"""Finds jobs that nobody is working on, and puts them back in the queue.

A worker that is killed can't say so. Its job stays ``running`` and its queue entry stays open, but
it stops sending signs of life. Every worker looks for such jobs now and then. The job's row is the
promise that it will be done, and the entry in the queue only delivers it. So wherever the entry got
lost, the row is enough to make a new one.

It doesn't have to be sure that the worker is dead. If it was only paused, it comes back with an
older run number than its replacement, and everything that it tries to write is refused.

Adapted from github.com/seanreed1111/idempotent-ingestion-pipeline (MIT) at
69ec9a11e498be956173ec09cabaff0d572ff758, src/ingest/reconciler.py. Changed: jobs instead of
documents, each job is put back in one transaction with its state, and it runs beside the queue's
own loops instead of in them, so that a long entry can't hold it up.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from loan_desk.jobs.states import Job, change_state, lock_job
from loan_desk.jobs.steps import leave_step
from loan_desk.ports import Deliveries, JobQueue

logger = structlog.get_logger()
Put = Callable[[AsyncConnection, UUID], Awaitable[None]]


class Reconciler:
    def __init__(
        self,
        engine: AsyncEngine,
        queue: JobQueue,
        *,
        silent_after: float,
        every: float,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._engine = engine
        self._queue = queue
        self._silent_after = silent_after
        self._every = every
        self._now = now

    async def run_forever(self) -> None:
        """Look at once, and then again and again until cancelled."""
        while True:
            try:
                await self.reconcile()
            except Exception:  # Postgres may be away. Whatever it is, the next look may work.
                logger.warning("cannot_look_for_lost_jobs", tries_again=True, exc_info=True)
            while await self._was_away():
                # The whole computer was asleep. Every worker looks silent then, this one included,
                # so they first get the time to show that they are back.
                logger.info("look_for_lost_jobs_skipped", reason="this program was paused")

    async def _was_away(self) -> bool:
        began = self._now()
        await asyncio.sleep(self._every)
        return self._now() - began > self._every + self._silent_after / 2

    async def reconcile(self) -> Sequence[UUID]:
        """Give every lost job a new entry, and return those. Many workers can do this at once."""
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                text("SELECT job_id, state FROM desk.jobs WHERE state IN ('queued', 'running')")
            )
            active = {row.job_id: row.state for row in rows}
            runs = await self._queue.runs(conn, silent_after=self._silent_after)
            withdrawals = await self._queue.withdrawals(conn, silent_after=self._silent_after)
        put_back = [
            job_id
            for job_id, state in active.items()
            if _is_lost(job_id, state, runs) and await self._try(self._put_back, job_id)
        ]
        for job_id in withdrawals.lost:
            await self._try(self._withdraw_again, job_id)
        return put_back

    async def _try(self, recover: Callable[[UUID], Awaitable[bool]], job_id: UUID) -> bool:
        """One job that can't be recovered now must not keep the others waiting."""
        try:
            return await recover(job_id)
        except Exception:
            logger.warning("cannot_recover_job", job_id=str(job_id), exc_info=True)
            return False

    async def _put_back(self, job_id: UUID) -> bool:
        async with self._engine.begin() as conn:
            job = await _lock_soon(conn, job_id)
            # Once more, now that nobody can change the job: another worker may have been faster.
            runs = await self._queue.runs(conn, silent_after=self._silent_after)
            if job.state not in ("queued", "running") or not _is_lost(job_id, job.state, runs):
                return False
            if job.state == "running":
                await leave_step(conn, job_id)
                await change_state(
                    conn, job_id, "queued", reason="its worker stopped without a word"
                )
            await self._replace(conn, job_id, self._queue.put_run)
        logger.warning("lost_job_put_back", job_id=str(job_id), was=job.state)
        return True

    async def _withdraw_again(self, job_id: UUID) -> bool:
        """The worker was killed while it took back what a cancelled job had proposed."""
        async with self._engine.begin() as conn:
            await _lock_soon(conn, job_id)
            withdrawals = await self._queue.withdrawals(conn, silent_after=self._silent_after)
            if job_id not in withdrawals.lost:
                return False
            await self._replace(conn, job_id, self._queue.put_withdrawal)
        logger.warning("lost_withdrawal_put_back", job_id=str(job_id))
        return True

    async def _replace(self, conn: AsyncConnection, job_id: UUID, put: Put) -> None:
        await self._queue.close_lost(conn, job_id, silent_after=self._silent_after)
        await put(conn, job_id)


async def _lock_soon(conn: AsyncConnection, job_id: UUID) -> Job:
    """The worker that was killed or paused may have been in the middle of a transaction."""
    await conn.execute(text("SET LOCAL lock_timeout = '2s'"))
    return await lock_job(conn, job_id)


def _is_lost(job_id: UUID, state: str, runs: Deliveries) -> bool:
    """A running job needs a worker that is alive. For a queued one, an entry in the queue will do.
    An entry that waits doesn't help a running job: whoever takes it leaves such a job alone."""
    if job_id in runs.in_hand:
        return False
    return state == "running" or job_id not in runs.waiting
