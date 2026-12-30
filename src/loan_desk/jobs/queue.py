"""The queue between the API and the workers: procrastinate, in the same Postgres as the jobs.

So a job and its queue entry are written in one transaction. Neither can be there without the
other, whatever stops in between.

Adapted from github.com/seanreed1111/idempotent-ingestion-pipeline (MIT) at
69ec9a11e498be956173ec09cabaff0d572ff758, src/ingest/queue.py and dispatchers.py. Changed: an
entry joins the caller's transaction, and there are two queues instead of one.
"""

import asyncio
from collections.abc import Awaitable, Callable
from uuid import UUID

import structlog
from procrastinate import App, PsycopgConnector, RetryStrategy
from procrastinate.exceptions import ConnectorException
from psycopg import InterfaceError, OperationalError
from psycopg_pool import PoolTimeout
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncConnection

# Two queues, each with a loop of its own, so that a cancelled job's proposals are taken back at
# once and not after another job has run.
RUNS, UPKEEP = "runs", "upkeep"
RUN, WITHDRAW = "run_job", "withdraw_proposals"
STOP_AFTER_SECONDS = 10  # what a running job gets to finish when its worker has to stop

RECONNECT_SECONDS = 2
# Half an hour of tries, further and further apart. Then the entry stays as failed.
RETRY = RetryStrategy(max_attempts=10, exponential_wait=2, retry_exceptions=[Exception])

logger = structlog.get_logger()
OnJob = Callable[[UUID], Awaitable[None]]


class ProcrastinateQueue:
    """A JobQueue. It only writes, on the caller's connection, so it needs none of its own."""

    def __init__(self) -> None:
        self._app = App(connector=PsycopgConnector())

    async def put_run(self, conn: AsyncConnection, job_id: UUID) -> None:
        await self._put(conn, RUN, RUNS, job_id)

    async def put_withdrawal(self, conn: AsyncConnection, job_id: UUID) -> None:
        await self._put(conn, WITHDRAW, UPKEEP, job_id)

    async def _put(self, conn: AsyncConnection, task: str, queue: str, job_id: UUID) -> None:
        raw = await conn.get_raw_connection()
        await self._app.configure_task(
            name=task, queue=queue, connection=raw.driver_connection
        ).defer_async(job_id=str(job_id))


async def work(database: URL, *, run: OnJob, withdraw: OnJob, waits: bool = True) -> None:
    """Hand entries to these two functions until cancelled, or until none are left.

    procrastinate stops when it loses its connection, and stops the job that is running. So this
    starts it again, until Postgres is back.
    """
    while True:
        reason = "the connection was closed"
        try:
            await _work_until_lost(database, run=run, withdraw=withdraw, waits=waits)
        except (ConnectorException, PoolTimeout, OperationalError) as error:
            cause = error.__cause__ if isinstance(error, ConnectorException) else error
            if not waits or not isinstance(cause, PoolTimeout | OperationalError | InterfaceError):
                raise  # a missing table doesn't come back by itself
            reason = str(cause)
        if not waits:
            return
        logger.warning("queue_connection_lost", reason=reason, tries_again=True)
        await asyncio.sleep(RECONNECT_SECONDS)


async def _work_until_lost(database: URL, *, run: OnJob, withdraw: OnJob, waits: bool) -> None:
    app = App(
        connector=PsycopgConnector(
            kwargs={
                "host": database.host,
                "port": database.port,
                "dbname": database.database,
                "user": database.username,
                "password": str(database.password),
                "options": "-c search_path=desk",
            },
            min_size=1,
            max_size=8,  # both loops keep one, to hear about new entries
        )
    )

    # A new try helps a job that couldn't be claimed. One that is already running isn't run again.
    # CancelledError isn't an Exception: a worker that stops has already made a new entry.
    @app.task(name=RUN, queue=RUNS, retry=RETRY)
    async def run_job(*, job_id: str) -> None:
        await run(UUID(job_id))

    # The loan book server may be down for a moment. Cancelling again starts over.
    @app.task(name=WITHDRAW, queue=UPKEEP, retry=RETRY)
    async def withdraw_proposals(*, job_id: str) -> None:
        await withdraw(UUID(job_id))

    async with app.open_async():
        loops = [
            asyncio.create_task(
                app.run_worker_async(
                    queues=[queue],
                    name=queue,
                    wait=waits,
                    concurrency=1,
                    install_signal_handlers=False,  # the program is told to stop, not this
                    shutdown_graceful_timeout=STOP_AFTER_SECONDS,
                )
            )
            for queue in (RUNS, UPKEEP)
        ]
        try:
            await asyncio.wait(
                loops,
                return_when=asyncio.FIRST_COMPLETED if waits else asyncio.ALL_COMPLETED,
            )
        finally:
            for loop in loops:
                loop.cancel()
            ends = await asyncio.gather(*loops, return_exceptions=True)
        for end in ends:
            if isinstance(end, Exception):
                raise end
