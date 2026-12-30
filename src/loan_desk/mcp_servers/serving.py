"""Runs the MCP servers over HTTP, for this computer only.

In Compose, each one runs in a container of its own. There it listens on all of the container's
addresses, or the other containers couldn't reach it, and it only answers requests to the name that
Compose gives it. Compose doesn't publish its port, so no other computer can connect.

Each server signs in to Postgres as its own role. The filings server's role can't touch the loan
book at all. Only the loan book server's role can write a loan term.
"""

import asyncio
import contextlib
import socket
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp

from loan_desk.clock import SystemClock
from loan_desk.db import open_engine
from loan_desk.filings.store import PostgresFilingStore
from loan_desk.loanbook.service import PostgresLoanBook
from loan_desk.mcp_servers.filings import filings_server
from loan_desk.mcp_servers.identity import RequireDevUser
from loan_desk.mcp_servers.loanbook import loan_book_server
from loan_desk.settings import Settings

HOST = "127.0.0.1"  # nobody else can connect, because nothing checks who is calling yet


class DevIdentityOff(Exception):
    """The servers would answer nobody."""


class _Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None]:
        """Leave Ctrl-C to the program that this server is a part of."""
        yield


@asynccontextmanager
async def listen(
    app: ASGIApp, port: int = 0, *, container_name: str | None = None, path: str = "/mcp"
) -> AsyncGenerator[str]:
    """Serve an app until the block ends, and give its address. Port 0 takes a free one."""
    with socket.create_server(("0.0.0.0" if container_name else HOST, port)) as listener:
        server = _Server(
            uvicorn.Config(app, log_level="warning", access_log=False, timeout_graceful_shutdown=2)
        )
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            while not (server.started or serving.done()):  # noqa: ASYNC110 (uvicorn has no event)
                await asyncio.sleep(0.01)
            if serving.done():
                await serving
                raise RuntimeError("The server stopped while it was starting.")
            yield f"http://{container_name or HOST}:{listener.getsockname()[1]}{path}"
        finally:
            server.should_exit = True
            try:
                await asyncio.shield(serving)
            except asyncio.CancelledError:  # a second one, from Ctrl-C while it was stopping
                await serving
                raise


def _check_dev_identity(settings: Settings) -> None:
    if not settings.allows_dev_identity:
        raise DevIdentityOff(
            "DESK_ALLOWS_DEV_IDENTITY isn't true. Until sign-in exists, the servers believe "
            "whatever name they are given, so they only run where you allow that. For this demo, "
            "copy .env.example to .env again, or add DESK_ALLOWS_DEV_IDENTITY=true to it."
        )


def allowed_hosts(container_name: str | None) -> list[str]:
    """The names a request may be addressed to. A web page could give its own name this computer's
    address, and then call the server from the browser. The browser still sends the page's name."""
    return [HOST, "localhost", *([container_name] if container_name else [])]


def _security(container_name: str | None) -> TransportSecuritySettings:
    hosts = [f"{host}:*" for host in allowed_hosts(container_name)]
    return TransportSecuritySettings(
        allowed_hosts=hosts, allowed_origins=[f"http://{host}" for host in hosts]
    )


@asynccontextmanager
async def serve_filings(
    settings: Settings, port: int = 0, container_name: str | None = None
) -> AsyncGenerator[str]:
    _check_dev_identity(settings)
    async with open_engine(settings, "filings_app") as engine:
        store = PostgresFilingStore(engine)
        await store.list_filings("")  # so that a missing database shows up now, with a reason
        app = filings_server(store).streamable_http_app(
            stateless_http=True, transport_security=_security(container_name)
        )
        app = RequireDevUser(app, allows_dev_identity=True)
        async with listen(app, port, container_name=container_name) as url:
            yield url


@asynccontextmanager
async def open_loan_book(settings: Settings) -> AsyncGenerator[PostgresLoanBook]:
    """The filings get connections of their own. The loan book reads them inside a transaction,
    and with one shared pool, enough of those at once would all wait for each other."""
    async with (
        open_engine(settings, "loanbook_app") as engine,
        open_engine(settings, "loanbook_app") as filings_engine,
    ):
        yield PostgresLoanBook(
            engine,
            PostgresFilingStore(filings_engine),
            SystemClock(),
            allows_self_approval=settings.allows_self_approval,
        )


@asynccontextmanager
async def serve_loan_book(
    settings: Settings, port: int = 0, container_name: str | None = None
) -> AsyncGenerator[str]:
    _check_dev_identity(settings)
    async with open_loan_book(settings) as loan_book:
        await loan_book.list_loans()  # as above
        app = loan_book_server(loan_book).streamable_http_app(
            stateless_http=True, transport_security=_security(container_name)
        )
        app = RequireDevUser(app, allows_dev_identity=True)
        async with listen(app, port, container_name=container_name) as url:
            yield url
