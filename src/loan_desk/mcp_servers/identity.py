"""Who is calling a server. Until phase 6 a header says so, and nothing checks it.

That is only fit for trying things out on one computer. So the servers answer nobody unless
``DESK_ALLOWS_DEV_IDENTITY`` is true, and ``serving.py`` lets only this computer connect. Phase 6
puts signed tokens here instead.
"""

from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, unquote
from uuid import UUID

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from loan_desk.loanbook.models import Actor, Refused

USER_HEADER = "X-Desk-Dev-User"
JOB_HEADER = "X-Desk-Job"
LOAN_HEADER = "X-Desk-Loan"
EPOCH_HEADER = "X-Desk-Epoch"
CLIENT_ID = "dev-header"  # how the audit log shows that a name was only claimed


def typed_actor(name: str) -> Actor:
    """Somebody who gave a name. Nothing checks it until phase 7 brings real sign-in."""
    return Actor(subject=f"typed:{name.casefold()}", name=name, client_id=CLIENT_ID)


def encoded_name(name: str) -> str:
    """The name as a header can carry it: percent-encoded, so it can hold any letter."""
    return quote(name, safe="")


def _caller(headers: Mapping[str, str]) -> Actor | None:
    try:
        return typed_actor(unquote(headers.get(USER_HEADER, ""), errors="strict").strip())
    except (UnicodeDecodeError, ValidationError):
        return None


class RequireDevUser:
    """Answers 401 to every request without a name, so that no tool can forget to ask."""

    def __init__(self, app: ASGIApp, *, allows_dev_identity: bool) -> None:
        self._app = app
        self._allows_dev_identity = allows_dev_identity

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not (
            self._allows_dev_identity and _caller(Headers(scope=scope))
        ):
            await JSONResponse({"error": "no_identity"}, status_code=401)(scope, receive, send)
            return
        await self._app(scope, receive, send)


def caller(ctx: Context[Any, Any]) -> Actor:
    """The person this call is for. Never an argument, so the model can't choose it."""
    found = _caller(ctx.headers or {})
    if found is None:
        raise ToolError("This call doesn't say who it is for.")
    return found


def job_on(ctx: Context[Any, Any], loan_id: str) -> UUID:
    """The job this call belongs to. The program sets it, not the model.

    The program also says which loan the job is for. Then the job can't touch another one, whatever
    the model has read.
    """
    headers = ctx.headers or {}
    if headers.get(LOAN_HEADER, loan_id) != loan_id:
        raise Refused("wrong_loan", f"This job isn't for {loan_id}. Use the loan in the task.")
    try:
        return UUID(headers.get(JOB_HEADER, ""))
    except ValueError:
        raise ToolError(f"This call belongs to no job: {JOB_HEADER} has to be a UUID.") from None


def epoch_on(ctx: Context[Any, Any]) -> int:
    """Which run of the job this call belongs to. A caller that is no worker has none."""
    raw = (ctx.headers or {}).get(EPOCH_HEADER, "0")
    if not (raw.isascii() and raw.isdecimal() and len(raw) < 10):
        raise ToolError(f"{EPOCH_HEADER} has to be a number.")
    return int(raw)
