"""Who is calling a server, and whether they may.

Every request needs a token that Keycloak has signed for this server. The MCP SDK asks
``auth/verifier.py`` about it, and answers 401 if it isn't good and 403 if it can't even read.
What a tool needs beyond that is in ``auth/scopes.py``. It is checked twice:

- ``ScopedServer`` checks right before a tool runs. This is the check that counts. It also leaves
  the tools that a caller can't use out of the list.
- ``RefusesByHeader`` answers 403 before that, as the MCP specification asks, for clients that name
  the tool in a header.

The job, the loan and the run come from headers that the program sets. They aren't proof of
anything: what a caller reaches with them is still only their own.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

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
from starlette.types import ASGIApp, Receive, Send
from starlette.types import Scope as AsgiScope

from loan_desk import __version__
from loan_desk.auth.scopes import READ_SCOPE, RESOURCES, TOOL_SCOPES, Scope, ServerName
from loan_desk.auth.verifier import KeycloakUnreachable, actor_of
from loan_desk.loanbook.models import Actor, Refused

JOB_HEADER = "X-Desk-Job"
LOAN_HEADER = "X-Desk-Loan"
EPOCH_HEADER = "X-Desk-Epoch"


class ScopedServer(MCPServer):
    """An MCP server that nobody can use without a token, and that gives each caller only the
    tools that their token allows. A tool that isn't in ``TOOL_SCOPES`` is for nobody."""

    def __init__(self, name: ServerName, *, verifier: TokenVerifier, issuer: str) -> None:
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
        self._tool_scopes: Mapping[str, Scope] = TOOL_SCOPES[name]
        self._metadata_url = build_resource_metadata_url(AnyHttpUrl(RESOURCES[name]))

    async def list_tools(self) -> list[OfferedTool]:
        return [tool for tool in await super().list_tools() if self._may_use(tool.name)]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        if not self._may_use(name):
            needed = self._tool_scopes.get(name)
            raise ToolError(
                f"This sign-in can't use {name}: it needs the scope {needed}."
                if needed
                else f"There is no tool {name}."
            )
        return await super().call_tool(name, arguments, context)

    def _may_use(self, tool: str) -> bool:
        token = get_access_token()
        return token is not None and self._tool_scopes.get(tool) in token.scopes

    def app(self, security: TransportSecuritySettings) -> ASGIApp:
        """The server as it goes on the network."""
        app = self.streamable_http_app(stateless_http=True, transport_security=security)
        app.user_middleware.insert(0, Middleware(WaitsForKeycloak))
        # At the end, so that it comes after the SDK has looked at the token.
        app.user_middleware.append(
            Middleware(
                RefusesByHeader, tool_scopes=self._tool_scopes, metadata_url=self._metadata_url
            )
        )
        return app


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
