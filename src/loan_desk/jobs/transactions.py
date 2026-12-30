"""One transaction, tried again while Postgres is away."""

import asyncio
import time
from collections.abc import Awaitable, Callable

import structlog
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

WRITE_AGAIN_FOR_SECONDS = 60

logger = structlog.get_logger()


async def write[T](engine: AsyncEngine, change: Callable[[AsyncConnection], Awaitable[T]]) -> T:
    """Give up after a minute. A try whose answer got lost may have been carried out, so
    ``change`` has to be safe to repeat."""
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
