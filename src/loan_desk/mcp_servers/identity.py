"""Who is calling a server, whether they may, and a row in the audit log about it.

Every request needs a token that Keycloak has signed for this server. The MCP SDK asks
``auth/verifier.py`` about it, and answers 401 if it isn't good and 403 if it can't even read.
What a tool needs beyond that is in ``auth/scopes.py``. It is checked twice:

- ``ScopedServer`` checks right before a tool runs. This is the check that counts. It also leaves
  the tools that a caller can't use out of the list.
- ``RefusesByHeader`` answers 403 before that, as the MCP specification asks, for clients that name
  the tool in a header.

Every call of somebody who has shown a good token gets one row in the audit log, before it gets its
answer. ``ScopedServer`` writes it, unless the loan book has done so already together with what it
changed. ``LogsWhatNoToolGot`` writes it for the calls that are turned away earlier. A request
without a good token has nobody to name in a row: ``auth/verifier.py`` notes it in the program's own
log.

The job, the loan and the run come from headers that the program sets. They aren't proof of
anything: what a caller reaches with them is still only their own.
"""

import asyncio
import contextlib
import hashlib
import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import structlog
from anyio import CancelScope
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser, RequireAuthMiddleware
from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.routes import build_resource_metadata_url
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import CallToolResult, InputRequiredResult
from mcp_types import Tool as OfferedTool
from pydantic import AnyHttpUrl
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Send
from starlette.types import Scope as AsgiScope

from loan_desk import __version__
from loan_desk.audit.log import Event, Outcome, ToolCall, current_call, fingerprint, names_in
from loan_desk.auth.scopes import READ_SCOPE, RESOURCES, TOOL_SCOPES, Scope, ServerName
from loan_desk.auth.verifier import KeycloakUnreachable, actor_of
from loan_desk.loanbook.models import Actor, Refused
from loan_desk.ports import AuditLog

JOB_HEADER = "X-Desk-Job"
LOAN_HEADER = "X-Desk-Loan"
EPOCH_HEADER = "X-Desk-Epoch"
TOOL_USE_ID = "claudecode/toolUseId"  # where Claude Code puts the model's name for a call
_TOOL_HAS_IT = "loan_desk.tool_has_it"  # in the request's scope: ``call_tool`` writes the row
_LONGEST_BODY = 4 * 1024 * 1024  # the SDK reads no longer one either
_WAITS_FOR_THE_REST = 5  # seconds, of a request that is refused already

logger = structlog.get_logger()


class ScopedServer(MCPServer):
    """An MCP server that nobody can use without a token, and that gives each caller only the
    tools that their token allows. A tool that isn't in ``TOOL_SCOPES`` is for nobody."""

    def __init__(
        self, name: ServerName, *, verifier: TokenVerifier, issuer: str, log: AuditLog
    ) -> None:
        super().__init__(
            name,
            version=__version__,
            log_level=None,
            token_verifier=verifier,
            auth=AuthSettings(
                issuer_url=AnyHttpUrl(issuer),
                resource_server_url=AnyHttpUrl(RESOURCES[name]),
                required_scopes=[READ_SCOPE[name]],
                validate_token_resource=True,  # again, after the verifier
            ),
        )
        self._name: ServerName = name
        self._log = log
        self._tool_scopes: Mapping[str, Scope] = TOOL_SCOPES[name]
        self._metadata_url = build_resource_metadata_url(AnyHttpUrl(RESOURCES[name]))

    async def list_tools(self) -> list[OfferedTool]:
        return [tool for tool in await super().list_tools() if self._may_use(tool.name)]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        if (scope := _scope_of(context)) is not None:
            scope[_TOOL_HAS_IT] = True
        call = ToolCall(fingerprint(arguments), _tool_use_id(context))
        outcome: Outcome = "error"  # unless it gets to an answer
        refusal = None
        before = current_call.set(call)
        try:
            if not self._may_use(name):
                outcome = "denied"
                needed = self._tool_scopes.get(name)
                raise ToolError(
                    f"This sign-in can't use {name}: it needs the scope {needed}."
                    if needed
                    else f"There is no tool {name}."
                )
            result = await super().call_tool(name, arguments, context)
            outcome, refusal = _outcome_of(result)
            return result
        finally:
            current_call.reset(before)
            # If the caller has hung up, the row is written all the same. Postgres ends this after
            # a while if it has to: see CONNECTION_OPTIONS in ``db.py``.
            with CancelScope(shield=True):
                if not call.is_logged:
                    ids = names_in(arguments, await self._parameters_of(name)) | call.ids
                    if refusal:
                        ids["refusal"] = refusal
                    await self._log_call(name, outcome, call, ids, context)

    async def _parameters_of(self, tool: str) -> Collection[str]:
        for offered in await super().list_tools():
            if offered.name == tool:
                return offered.input_schema.get("properties", {})
        return ()

    async def _log_call(
        self,
        tool: str,
        outcome: Outcome,
        call: ToolCall,
        ids: Mapping[str, Any],
        context: Context[Any, Any] | None,
    ) -> None:
        """If this fails, what the tool found out isn't given to anybody."""
        token = get_access_token()
        event = Event(
            server=self._name,
            tool=tool,
            outcome=outcome,
            arguments_sha256=call.arguments_sha256,
            ids=ids,
            actor=actor_of(token) if token else None,
            job_id=call.job_id or _job_in((context.headers if context else None) or {}),
            tool_use_id=call.tool_use_id,
        )
        try:
            await self._log.append(event)
        except Exception as error:
            logger.exception("call_not_logged", server=self._name, tool=tool, outcome=outcome)
            raise ToolError(
                "This call couldn't be written to the audit log, so it gets no answer. Try again."
            ) from error

    def _may_use(self, tool: str) -> bool:
        token = get_access_token()
        return token is not None and self._tool_scopes.get(tool) in token.scopes

    def app(self, security: TransportSecuritySettings) -> ASGIApp:
        """The server as it goes on the network."""
        app = self.streamable_http_app(stateless_http=True, transport_security=security)
        app.user_middleware.insert(0, Middleware(WaitsForKeycloak))
        # At the end, so that they come after the SDK has looked at the token.
        app.user_middleware += [
            Middleware(LogsWhatNoToolGot, server=self._name, log=self._log),
            Middleware(
                RefusesByHeader, tool_scopes=self._tool_scopes, metadata_url=self._metadata_url
            ),
        ]
        return app


def _scope_of(context: Context[Any, Any] | None) -> AsgiScope | None:
    request = context.request_context.request if context else None
    return getattr(request, "scope", None)


def _tool_use_id(context: Context[Any, Any] | None) -> str | None:
    meta = (context.request_context.meta if context else None) or {}
    return _text_or_none(meta.get(TOOL_USE_ID))


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _job_in(headers: Mapping[str, str]) -> UUID | None:
    """The job that a call says it is for, if it says so properly."""
    try:
        return UUID(headers.get(JOB_HEADER, ""))
    except ValueError:
        return None


def _outcome_of(result: CallToolResult | InputRequiredResult) -> tuple[Outcome, str | None]:
    """How a tool's answer goes into the log, with the code if a rule said no."""
    if not isinstance(result, CallToolResult) or not result.is_error:
        return "ok", None
    refusal = _text_or_none((result.structured_content or {}).get("refused"))
    return ("refused" if refusal else "error"), refusal


_UNREADABLE, _NO_NAME = "(unreadable)", "(no name)"


@dataclass(frozen=True)
class _Asked:
    """What a request wants of a tool, as far as that can be told."""

    tool: str
    arguments_sha256: str
    ids: Mapping[str, str] = field(default_factory=dict)
    tool_use_id: str | None = None


class LogsWhatNoToolGot:
    """Logs the calls that were turned away before any tool heard of them: for want of a permission,
    or because the request was wrong. Nobody gets such an answer before it is in the log."""

    def __init__(self, app: ASGIApp, *, server: ServerName, log: AuditLog) -> None:
        self._app = app
        self._server: ServerName = server
        self._log = log

    async def __call__(self, scope: AsgiScope, receive: Receive, send: Send) -> None:
        user = scope.get("user")
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"  # every call is one
            or not isinstance(user, AuthenticatedUser)
        ):
            await self._app(scope, receive, send)
            return
        headers, body = Headers(scope=scope), bytearray()
        has_all = is_logged = False

        async def listen() -> Message:
            nonlocal has_all
            message = await receive()
            if message["type"] == "http.disconnect":
                has_all = True
            elif not has_all:
                if len(body) <= _LONGEST_BODY:
                    body.extend(message.get("body", b""))
                has_all = not message.get("more_body", False)
            return message

        async def log() -> None:
            nonlocal is_logged
            if is_logged or scope.get(_TOOL_HAS_IT):
                return
            with CancelScope(shield=True):
                if asked := _asked_in(bytes(body), headers):
                    await self._log.append(self._event(user, headers, asked))
                is_logged = True

        async def answer(message: Message) -> None:
            # An event stream begins before the tool does, so there only its first event counts.
            is_start = message["type"] == "http.response.start"
            is_stream = is_start and "event-stream" in Headers(raw=message["headers"]).get(
                "content-type", ""
            )
            if not scope.get(_TOOL_HAS_IT) and not is_stream and (is_start or message.get("body")):
                with contextlib.suppress(TimeoutError):  # and then it goes by what has come
                    async with asyncio.timeout(_WAITS_FOR_THE_REST):
                        while not has_all and len(body) <= _LONGEST_BODY:
                            await listen()  # a refusal can come before anybody has read it
                await log()
            await send(message)

        try:
            await self._app(scope, listen, answer)
        finally:
            await log()  # nobody waited for the answer

    def _event(self, user: AuthenticatedUser, headers: Headers, asked: _Asked) -> Event:
        tool, scopes = asked.tool, TOOL_SCOPES[self._server]
        named = headers.get("mcp-name", "")
        if _is_call(headers) and named in scopes and scopes[named] not in user.scopes:
            tool = named  # it was turned away for this one, whatever the request itself says
        is_known_call = tool not in (_UNREADABLE, _NO_NAME)
        may = READ_SCOPE[self._server] in user.scopes and (
            not is_known_call or scopes.get(tool) in user.scopes
        )
        return Event(
            server=self._server,
            tool=tool,
            outcome="error" if may else "denied",
            arguments_sha256=asked.arguments_sha256,
            ids=asked.ids,
            actor=actor_of(user.access_token),
            job_id=_job_in(headers),
            tool_use_id=asked.tool_use_id,
        )


def _is_call(headers: Headers) -> bool:
    return headers.get("mcp-method") == "tools/call"


def _asked_in(body: bytes, headers: Headers) -> _Asked | None:
    """None if the request asks nothing of a tool. One that can't be read may have been meant to.

    The SDK takes one call in a request. If there are several, it does none of them, and the first
    one stands for all."""
    name = headers.get("mcp-name") or _NO_NAME if _is_call(headers) else None
    nothing_more = _Asked(name or _UNREADABLE, hashlib.sha256(body).hexdigest())
    try:
        sent = json.loads(body)
    except (ValueError, RecursionError):
        return nothing_more
    for each in sent if isinstance(sent, list) else [sent]:
        if isinstance(each, Mapping) and each.get("method") == "tools/call":
            break
    else:
        return nothing_more if name else None
    params = each.get("params")
    params = params if isinstance(params, Mapping) else {}
    arguments, meta = params.get("arguments"), params.get("_meta")
    return _Asked(
        tool=_text_or_none(params.get("name")) or _NO_NAME,
        arguments_sha256=fingerprint({} if arguments is None else arguments),
        ids=names_in(arguments) if isinstance(arguments, Mapping) else {},
        tool_use_id=_text_or_none(meta.get(TOOL_USE_ID)) if isinstance(meta, Mapping) else None,
    )


class RefusesByHeader:
    """Answers 403 to a call whose headers name a tool that the token isn't good enough for."""

    def __init__(
        self, app: ASGIApp, *, tool_scopes: Mapping[str, Scope], metadata_url: AnyHttpUrl
    ) -> None:
        self._app = app
        self._guarded = {
            tool: RequireAuthMiddleware(app, [scope], metadata_url)
            for tool, scope in tool_scopes.items()
        }

    async def __call__(self, scope: AsgiScope, receive: Receive, send: Send) -> None:
        app = self._app
        if scope["type"] == "http" and isinstance(scope.get("user"), AuthenticatedUser):
            headers = Headers(scope=scope)
            if headers.get("mcp-method") == "tools/call":
                app = self._guarded.get(headers.get("mcp-name", ""), app)
        await app(scope, receive, send)


class WaitsForKeycloak:
    """Answers 503 as long as Keycloak can't be asked whether a token is good."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: AsgiScope, receive: Receive, send: Send) -> None:
        try:
            await self._app(scope, receive, send)
        except KeycloakUnreachable as error:  # before anything has been answered
            await JSONResponse(
                {"error": "sign_in_unavailable", "error_description": str(error)}, status_code=503
            )(scope, receive, send)


def caller() -> Actor:
    """The person this call is for, from the token. Never an argument, so the model can't choose."""
    token = get_access_token()
    if token is None:
        raise ToolError("This call has no token.")
    return actor_of(token)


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
