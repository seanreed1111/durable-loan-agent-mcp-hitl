"""The queue between the API and the workers: procrastinate, in the same Postgres as the jobs.

So a job and its queue entry are written in one transaction. Neither can be there without the
other, whatever stops in between.

Adapted from github.com/seanreed1111/idempotent-ingestion-pipeline (MIT) at
69ec9a11e498be956173ec09cabaff0d572ff758, src/ingest/queue.py and dispatchers.py. Changed: an
entry joins the caller's transaction, there are two queues instead of one, and whether a worker is
gone is read together with the entries, in the reconciler's transaction.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from uuid import UUID

import structlog
from procrastinate import App, PsycopgConnector, RetryStrategy
from procrastinate.exceptions import ConnectorException
from psycopg import InterfaceError, OperationalError
from psycopg.errors import ForeignKeyViolation
from psycopg_pool import PoolTimeout
from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import AsyncConnection

from loan_desk.ports import Deliveries

# Two queues, each with a loop of its own, so that a cancelled job's proposals are taken back at
# once and not after another job has run.
RUNS, UPKEEP = "runs", "upkeep"
RUN, WITHDRAW = "run_job", "withdraw_proposals"
STOP_AFTER_SECONDS = 10  # what a running job gets to finish when its worker has to stop

RECONNECT_SECONDS = 2
# Postgres was away, or this worker was. After a long pause, such as a laptop asleep, another worker
# has removed its row, and then it can't take an entry until it has signed in again.
COMES_BACK = (PoolTimeout, OperationalError, InterfaceError, ForeignKeyViolation)
# Half an hour of tries, further and further apart. Then the entry stays as failed.
RETRY = RetryStrategy(max_attempts=10, exponential_wait=2, retry_exceptions=[Exception])

logger = structlog.get_logger()
OnJob = Callable[[UUID], Awaitable[None]]


# A worker that starts removes the rows of workers that are gone. Then the entry names none.
_IS_LOST = """
status = 'doing' AND NOT EXISTS (
  SELECT FROM desk.procrastinate_workers w
  WHERE w.id = worker_id AND w.last_heartbeat >= now() - make_interval(secs => :silent_after)
)
"""


class ProcrastinateQueue:
    """A JobQueue. It works on the caller's connection, so it needs none of its own."""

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

    async def runs(self, conn: AsyncConnection, *, silent_after: float) -> Deliveries:
        return await self._deliveries(conn, RUN, silent_after)

    async def withdrawals(self, conn: AsyncConnection, *, silent_after: float) -> Deliveries:
        return await self._deliveries(conn, WITHDRAW, silent_after)

    async def _deliveries(
        self, conn: AsyncConnection, task: str, silent_after: float
    ) -> Deliveries:
        rows = await conn.execute(
            text(
                f"""
                SELECT CAST(args ->> 'job_id' AS uuid) AS job_id,
                       CASE WHEN status = 'todo' THEN 'waiting'
                            WHEN {_IS_LOST} THEN 'lost' ELSE 'in_hand' END AS place
                FROM desk.procrastinate_jobs
                WHERE task_name = :task AND status IN ('todo', 'doing')
                """
            ),
            {"task": task, "silent_after": silent_after},
        )
        found: Mapping[str, set[UUID]] = {place: set() for place in Deliveries._fields}
        for row in rows.mappings():
            found[row["place"]].add(row["job_id"])
        return Deliveries(**found)

    async def close_lost(self, conn: AsyncConnection, job_id: UUID, *, silent_after: float) -> None:
        # The library's own function, so that its record of what happened stays complete.
        await conn.execute(
            text(
                f"""
                SELECT desk.procrastinate_finish_job_v1(id, 'failed', false)
                FROM (
                  SELECT id FROM desk.procrastinate_jobs
                  WHERE args ->> 'job_id' = :job_id AND {_IS_LOST}
                  FOR UPDATE
                ) lost
                """
            ),
            {"job_id": str(job_id), "silent_after": silent_after},
        )


async def work(
    database: URL,
    *,
    run: OnJob,
    withdraw: OnJob,
    waits: bool = True,
    heartbeat_seconds: float = 10,
    silent_after: float = 60,
) -> None:
    """Hand entries to these two functions until cancelled, or until none are left.

    procrastinate stops when it loses its connection, and stops the job that is running. So this
    starts it again, until Postgres is back.
    """
    while True:
        reason = "the connection was closed"
        try:
            await _work_until_lost(
                database,
                run=run,
                withdraw=withdraw,
                waits=waits,
                heartbeat_seconds=heartbeat_seconds,
                silent_after=silent_after,
            )
        except (ConnectorException, PoolTimeout, OperationalError) as error:
            cause = error.__cause__ if isinstance(error, ConnectorException) else error
            if not waits or not isinstance(cause, COMES_BACK):
                raise  # a missing table doesn't come back by itself
            reason = str(cause)
        if not waits:
            return
        logger.warning("queue_connection_lost", reason=reason, tries_again=True)
        await asyncio.sleep(RECONNECT_SECONDS)


async def _work_until_lost(
    database: URL,
    *,
    run: OnJob,
    withdraw: OnJob,
    waits: bool,
    heartbeat_seconds: float,
    silent_after: float,
) -> None:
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
                    update_heartbeat_interval=heartbeat_seconds,
                    stalled_worker_timeout=silent_after,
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
