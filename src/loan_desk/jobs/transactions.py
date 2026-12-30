"""One transaction, tried again while Postgres is away."""

import asyncio
import time
from collections.abc import Awaitable, Callable

import structlog
from psycopg.errors import TransactionTimeout
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

WRITE_AGAIN_FOR_SECONDS = 60
WAIT_SECONDS = 1.0

logger = structlog.get_logger()


async def write[T](engine: AsyncEngine, change: Callable[[AsyncConnection], Awaitable[T]]) -> T:
    """Give up after a minute. A try whose answer got lost may have been carried out, so
    ``change`` has to be safe to repeat."""
    deadline = time.monotonic() + WRITE_AGAIN_FOR_SECONDS
    while True:
        try:
            async with engine.begin() as conn:
                return await change(conn)
        except DBAPIError as error:
            is_away = isinstance(error, (OperationalError, InterfaceError))
            # The last one: this program was paused in the middle, and Postgres gave up on it.
            was_ended = isinstance(error.orig, TransactionTimeout)
            if not (is_away or was_ended) or time.monotonic() > deadline:
                raise
            logger.warning("write_failed", tries_again=True, exc_info=True)
            await asyncio.sleep(WAIT_SECONDS)
