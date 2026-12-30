"""The FastAPI app, and how it is served.

It has no rights on the loan book or the filings. Whether a loan exists, it asks the filings server.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.middleware.trustedhost import TrustedHostMiddleware

from loan_desk import __version__
from loan_desk.api import jobs
from loan_desk.api.desk import Desk, typed_person
from loan_desk.auth.file_token_source import saved_sign_ins
from loan_desk.auth.verifier import KeycloakUnreachable
from loan_desk.clock import SystemClock
from loan_desk.db import open_engine
from loan_desk.jobs.control import KeyReused, LoanIsBusy, NotYours
from loan_desk.jobs.queue import ProcrastinateQueue
from loan_desk.jobs.spend import SpendLimitReached, SpendLimits
from loan_desk.jobs.states import MoveRefused, NoSuchJob
from loan_desk.mcp_client import McpFilings, ToolCallFailed
from loan_desk.mcp_servers.serving import allowed_hosts, listen
from loan_desk.ports import SignInNeeded
from loan_desk.settings import Settings

logger = structlog.get_logger()

STATUS = {NoSuchJob: 404, NotYours: 403, KeyReused: 409, MoveRefused: 409, SpendLimitReached: 409}


class NoDevUser(Exception):
    """The API doesn't know who its requests are from."""


def create_app(desk: Desk, *, container_name: str | None = None) -> FastAPI:
    app = FastAPI(
        title="Loan amendment desk",
        version=__version__,
        description="Start a job that reads a loan's filings and proposes changes. Nothing is "
        "written to the loan until a person approves it.",
    )
    app.state.desk = desk
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts(container_name))
    app.include_router(jobs.router)

    @app.get("/healthz", tags=["service"])
    async def healthz() -> dict[str, str]:
        async with desk.engine.connect() as conn:
            await conn.execute(text("SELECT FROM desk.jobs LIMIT 1"))
        return {"status": "ok"}

    async def explain(_: Request, error: Exception) -> JSONResponse:
        status = next(status for kind, status in STATUS.items() if isinstance(error, kind))
        return JSONResponse({"detail": str(error)}, status_code=status)

    for kind in STATUS:
        app.add_exception_handler(kind, explain)

    @app.exception_handler(LoanIsBusy)
    async def point_to_the_other_job(_: Request, error: LoanIsBusy) -> JSONResponse:
        other = f"/jobs/{error.job_id}"
        return JSONResponse(
            {"detail": str(error), "active_job": other},
            status_code=409,
            headers={"Location": other},
        )

    @app.exception_handler(ToolCallFailed)
    async def server_is_down(_: Request, error: ToolCallFailed) -> JSONResponse:
        logger.warning("filings_server_failed", problem=str(error))
        return JSONResponse(
            {"detail": "The filings server doesn't answer. Try again in a moment."}, status_code=503
        )

    @app.exception_handler(SignInNeeded)
    @app.exception_handler(KeycloakUnreachable)
    async def no_sign_in(_: Request, error: Exception) -> JSONResponse:
        logger.warning("no_token", problem=str(error))
        return JSONResponse({"detail": str(error)}, status_code=503)

    return app


@asynccontextmanager
async def serve_api(
    settings: Settings, port: int = 0, container_name: str | None = None
) -> AsyncGenerator[str]:
    if settings.dev_user is None:
        raise NoDevUser(
            "DESK_DEV_USER isn't set. Until people can sign in on a page, the job API takes every "
            "request to be from that person. Add DESK_DEV_USER=Alice to .env."
        )
    person = typed_person(settings.dev_user)
    sign_in = saved_sign_ins(settings, "desk-agent")(person.name)
    async with open_engine(settings, "desk_api") as engine:
        async with engine.connect() as conn:  # a wrong password shows now, not at a request
            await conn.execute(text("SELECT FROM desk.jobs LIMIT 1"))
        desk = Desk(
            engine=engine,
            queue=ProcrastinateQueue(),
            limits=SpendLimits.of(settings, SystemClock()),
            filings=McpFilings(settings.filings_url, sign_in),
            person=person,
        )
        app = create_app(desk, container_name=container_name)
        async with listen(app, port, container_name=container_name, path="") as url:
            yield url
