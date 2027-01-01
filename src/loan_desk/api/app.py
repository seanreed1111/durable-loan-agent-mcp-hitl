"""The FastAPI app, and how it is served.

It has no rights on the loan book or the filings. Whether a loan exists, it asks the filings server.

The same program answers at two addresses. People sign in at ``http://desk.localhost``, and only
there does a browser send the session's cookie. ``http://127.0.0.1`` has the API's documentation,
whose script comes from another website. To a browser these are two sites, so that script can't do
anything in the name of whoever is signed in. A program such as curl can use either.
"""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import Response

from loan_desk import __version__
from loan_desk.api import (
    change_sets,
    forms,
    jobs,
    page_layout,
    pages,
    proposal_pages,
    question_pages,
)
from loan_desk.api.desk import Approvals, Desk
from loan_desk.api.reception import Reception
from loan_desk.api.session import NotMeant, NotSignedIn, Session, Sessions
from loan_desk.auth.login import Login
from loan_desk.auth.oauth_apps import StoredTokenSource, sign_ins_of
from loan_desk.auth.scopes import READ_SCOPE, Scope
from loan_desk.auth.verifier import KeycloakRefuses, KeycloakUnreachable, SigningKeys
from loan_desk.clock import SystemClock
from loan_desk.db import open_engine
from loan_desk.jobs.control import KeyReused, LoanIsBusy, NotYours
from loan_desk.jobs.decisions import Deliverer
from loan_desk.jobs.faults import Faults
from loan_desk.jobs.forms import AnswerIncomplete, AnswerRefused, NoSuchQuestion
from loan_desk.jobs.queue import ProcrastinateQueue
from loan_desk.jobs.spend import SpendLimitReached, SpendLimits
from loan_desk.jobs.states import MoveRefused, NoSuchJob
from loan_desk.loanbook.models import Refused
from loan_desk.mcp_client import McpApprovalBook, McpFilings, ToolCallFailed
from loan_desk.mcp_servers.serving import HOST, allowed_hosts, listen
from loan_desk.ports import RoleMissing, SignInNeeded
from loan_desk.settings import DESK_NAME, Settings

logger = structlog.get_logger()

STATUS = {
    NotSignedIn: 401,
    SignInNeeded: 401,
    NotMeant: 403,
    NotYours: 403,
    RoleMissing: 403,
    NoSuchJob: 404,
    NoSuchQuestion: 404,
    AnswerRefused: 409,
    AnswerIncomplete: 422,
    KeyReused: 409,
    MoveRefused: 409,
    SpendLimitReached: 409,
}
DOCUMENTATION = ("/docs", "/redoc")
AS_JSON = ("/jobs", "/change-sets", "/forms")
FOR_EVERY_ADDRESS = ("/healthz", "/openapi.json", *AS_JSON)
NOT_A_PAGE = (*DOCUMENTATION, *FOR_EVERY_ADDRESS)


def create_app(desk: Desk, *, issuer: str, container_name: str | None = None) -> FastAPI:
    app = FastAPI(
        title="Loan amendment desk",
        version=__version__,
        description="Start a job that reads a loan's filings and proposes changes, answer what it "
        "asks, and decide on what it proposes. Nothing is written to the loan until a person "
        "approves it. Sign in at "
        f"{desk.url} first: every request here needs the cookie of that session.",
    )
    app.state.desk = desk
    app.include_router(jobs.router)
    app.include_router(forms.router)
    app.include_router(change_sets.router)
    app.include_router(pages.router)
    app.include_router(proposal_pages.router)
    app.include_router(question_pages.router)
    page_headers = page_layout.page_headers(issuer)

    @app.middleware("http")
    async def keep_the_two_addresses_apart(
        request: Request, answer: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        path = request.url.path
        is_desk = request.url.hostname == DESK_NAME
        if is_desk and path.startswith(DOCUMENTATION):
            port = urlsplit(desk.url).port
            return RedirectResponse(f"http://{HOST}:{port}{path}", status_code=307)
        if not is_desk and not path.startswith((*DOCUMENTATION, *FOR_EVERY_ADDRESS)):
            return RedirectResponse(desk.url, status_code=303)
        response = await answer(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        if is_desk:
            response.headers.update(page_headers)
        return response

    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=[DESK_NAME, *allowed_hosts(container_name)]
    )

    @app.get("/healthz", tags=["service"])
    async def healthz() -> dict[str, str]:
        async with desk.engine.connect() as conn:
            await conn.execute(text("SELECT FROM desk.jobs LIMIT 1"))
        return {"status": "ok"}

    def answer_with(
        request: Request, status: int, detail: str, headers: dict[str, str] | None = None
    ) -> Response:
        """A program gets JSON, and a browser a page."""
        if request.url.path.startswith(NOT_A_PAGE) or request.url.hostname != DESK_NAME:
            return JSONResponse({"detail": detail}, status_code=status, headers=headers)
        answer = page_layout.problem_page(detail, status=status)
        answer.headers.update(headers or {})
        return answer

    async def explain(request: Request, error: Exception) -> Response:
        status = next(status for kind, status in STATUS.items() if isinstance(error, kind))
        if status == 401 and not request.url.path.startswith(AS_JSON):
            return page_layout.signed_out_page(error, status=status)
        return answer_with(request, status, str(error))

    for kind in STATUS:
        app.add_exception_handler(kind, explain)

    @app.exception_handler(HTTPException)
    async def no_such_address(request: Request, error: HTTPException) -> Response:
        headers = dict(error.headers) if error.headers else None
        return answer_with(request, error.status_code, error.detail, headers)

    @app.exception_handler(RequestValidationError)
    async def not_understood(request: Request, error: RequestValidationError) -> Response:
        """Doesn't say what was sent, which needn't be something that JSON can hold."""
        if not request.url.path.startswith(NOT_A_PAGE):
            return answer_with(request, 404, "There is nothing at this address.")
        wrong = [{key: each[key] for key in ("type", "loc", "msg")} for each in error.errors()]
        return JSONResponse({"detail": wrong}, status_code=422)

    @app.exception_handler(LoanIsBusy)
    async def point_to_the_other_job(_: Request, error: LoanIsBusy) -> JSONResponse:
        other = f"/jobs/{error.job_id}"
        return JSONResponse(
            {"detail": str(error), "active_job": other},
            status_code=409,
            headers={"Location": other},
        )

    @app.exception_handler(Refused)
    async def refused(_: Request, error: Refused) -> JSONResponse:
        return JSONResponse(
            {"detail": str(error), "code": error.code}, status_code=change_sets.status_of(error)
        )

    @app.exception_handler(ToolCallFailed)
    async def server_is_down(request: Request, error: ToolCallFailed) -> Response:
        asked = "filings" if request.url.path.startswith("/jobs") else "loan book"
        logger.warning("server_failed", server=asked, problem=str(error))
        return answer_with(
            request, 503, f"The {asked} server doesn't answer. Try again in a moment."
        )

    @app.exception_handler(KeycloakRefuses)
    @app.exception_handler(KeycloakUnreachable)
    async def no_token(request: Request, error: Exception) -> Response:
        logger.warning("no_token", problem=str(error))
        return answer_with(request, 503, str(error))

    return app


def open_desk(settings: Settings, engine: AsyncEngine) -> Desk:
    """``engine`` is signed in as desk_api. Nobody is asked anything yet."""
    keys = SigningKeys(settings.keycloak_url, SystemClock())
    agent = sign_ins_of(settings, "desk-agent", engine, keys)
    web = sign_ins_of(settings, "desk-web", engine, keys)
    sessions = Sessions(engine, settings.tokens_key("desk-web"))
    queue = ProcrastinateQueue()
    reception = Reception(
        engine=engine,
        queue=queue,
        sessions=sessions,
        login=Login(settings, keys, SystemClock()),
        web=web.app,
        agent=agent.app,
        stores=(agent.store, web.store),
    )

    def approvals(session: Session) -> Approvals:
        def sign_in(needs: frozenset[Scope] | None = None) -> StoredTokenSource:
            return StoredTokenSource(
                web.app,
                session.person,
                "desk-web",
                settings,
                keys,
                SystemClock(),
                account=session.session_key,
                needs=needs,
            )

        url = settings.loanbook_url
        to_decide = sign_in()
        return Approvals(
            reads=McpApprovalBook(url, sign_in(frozenset({READ_SCOPE["loanbook"]}))),
            decides=McpApprovalBook(url, to_decide),
            to_decide=to_decide,
        )

    return Desk(
        url=settings.desk_url,
        engine=engine,
        queue=queue,
        limits=SpendLimits.of(settings, SystemClock()),
        sessions=sessions,
        reception=reception,
        is_still_known=reception.is_still_known,
        filings=lambda person: McpFilings(settings.filings_url, agent.of(person)),
        agent_sign_ins=agent.of,
        approvals=approvals,
        allows_self_approval=settings.allows_self_approval,
        faults=Faults.of(settings),
    )


@asynccontextmanager
async def serve_api(
    settings: Settings, port: int | None = None, container_name: str | None = None
) -> AsyncGenerator[str]:
    async with open_engine(settings, "desk_api") as engine:
        async with engine.connect() as conn:  # a wrong password shows now, not at a request
            await conn.execute(text("SELECT FROM desk.web_sessions LIMIT 1"))
        desk = open_desk(settings, engine)
        app = create_app(desk, issuer=settings.sign_in_issuer, container_name=container_name)
        port = settings.api_port if port is None else port
        delivering = asyncio.create_task(Deliverer(engine, desk.queue, desk.book_for).run_forever())
        try:
            async with listen(app, port, container_name=container_name, path="") as url:
                yield url
        finally:
            delivering.cancel()
            await asyncio.gather(delivering, return_exceptions=True)
