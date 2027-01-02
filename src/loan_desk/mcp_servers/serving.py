"""Runs the MCP servers over HTTP, for this computer only.

In Compose, each one runs in a container of its own. There it listens on all of the container's
addresses, or the other containers couldn't reach it, and it only answers requests to the name that
Compose gives it. Compose doesn't publish its port, so no other computer can connect.

Neither server answers anybody without a token from Keycloak: see ``identity.py``.

Each server signs in to Postgres as its own role. The filings server's role can't touch the loan
book at all. Only the loan book server's role can write a loan term.
"""

import asyncio
import contextlib
import socket
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp

from loan_desk.audit.log import PostgresAuditLog
from loan_desk.auth.scopes import RESOURCES, ServerName
from loan_desk.auth.verifier import KeycloakVerifier, SigningKeys
from loan_desk.clock import SystemClock
from loan_desk.db import open_engine
from loan_desk.filings.store import PostgresFilingStore
from loan_desk.loanbook.service import PostgresLoanBook
from loan_desk.mcp_servers.filings import filings_server
from loan_desk.mcp_servers.loanbook import loan_book_server
from loan_desk.settings import Settings

Wrap = Callable[[ASGIApp], ASGIApp]
HOST = "127.0.0.1"  # nobody else can connect: this is plain HTTP, so a token could be read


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


def allowed_hosts(container_name: str | None) -> list[str]:
    """The names a request may be addressed to. A web page could give its own name this computer's
    address, and then call the server from the browser. The browser still sends the page's name."""
    return [HOST, "localhost", *([container_name] if container_name else [])]


def _security(server: ServerName, container_name: str | None) -> TransportSecuritySettings:
    own_name = urlsplit(RESOURCES[server]).hostname
    hosts = [f"{host}:*" for host in {own_name, *allowed_hosts(container_name)}]
    return TransportSecuritySettings(
        allowed_hosts=hosts, allowed_origins=[f"http://{host}" for host in hosts]
    )


def _verifier(settings: Settings, server: ServerName) -> KeycloakVerifier:
    keys = SigningKeys(settings.keycloak_url, SystemClock())
    return KeycloakVerifier(server, settings.sign_in_issuer, keys)


def _as_it_is(app: ASGIApp) -> ASGIApp:
    return app


@asynccontextmanager
async def serve_filings(
    settings: Settings,
    port: int = 0,
    container_name: str | None = None,
    *,
    wrap: Wrap = _as_it_is,
) -> AsyncGenerator[str]:
    """``wrap`` puts something around the whole server, such as what the kill benchmark listens
    with."""
    async with open_engine(settings, "filings_app") as engine:
        store = PostgresFilingStore(engine)
        await store.list_filings("")  # so that a missing database shows up now, with a reason
        server = filings_server(
            store,
            _verifier(settings, "filings"),
            settings.sign_in_issuer,
            PostgresAuditLog(engine),
        )
        app = server.app(_security("filings", container_name))
        async with listen(wrap(app), port, container_name=container_name) as url:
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
            approval_ttl=settings.approval_ttl,
        )


@asynccontextmanager
async def serve_loan_book(
    settings: Settings,
    port: int = 0,
    container_name: str | None = None,
    *,
    wrap: Wrap = _as_it_is,
) -> AsyncGenerator[str]:
    """``wrap`` is as above."""
    async with (
        open_loan_book(settings) as loan_book,
        open_engine(settings, "loanbook_app") as engine,
    ):
        await loan_book.list_loans()  # as above
        server = loan_book_server(
            loan_book,
            _verifier(settings, "loanbook"),
            settings.sign_in_issuer,
            PostgresAuditLog(engine),
        )
        app = server.app(_security("loanbook", container_name))
        async with listen(wrap(app), port, container_name=container_name) as url:
            yield url
