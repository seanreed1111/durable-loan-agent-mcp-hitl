"""The programs' side of the MCP servers: the same tools that the agent uses, as typed calls.

The agent calls its tools through Claude Code. The program around it, and the person who approves,
go through here.
"""

import json
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any, get_args
from uuid import UUID

import httpx2
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp_types import CallToolResult, TextContent
from pydantic import TypeAdapter

from loan_desk.auth.scopes import ServerName
from loan_desk.loanbook.models import (
    Actor,
    ChangeSet,
    Decision,
    DecisionResult,
    RefusalCode,
    Refused,
    SetStatus,
    TermDefinition,
    TrackedTerms,
)
from loan_desk.mcp_servers.filing_text import as_written, in_every_text
from loan_desk.mcp_servers.identity import EPOCH_HEADER, JOB_HEADER, LOAN_HEADER
from loan_desk.ports import Filing, FilingFlags, SignInNeeded, Token, TokenSource


class ToolCallFailed(Exception):
    """A server couldn't do what it was asked, for a reason that isn't one of its rules."""


class ServerUnreachable(ToolCallFailed):
    """The server didn't answer at all. It may do so later."""


def request_headers(
    token: Token, job_id: UUID | None = None, loan_id: str | None = None, epoch: int = 0
) -> dict[str, str]:
    """What goes with every request. The first one is a secret."""
    headers = {
        "Authorization": f"Bearer {token.value.get_secret_value()}",
        JOB_HEADER: None if job_id is None else str(job_id),
        LOAN_HEADER: loan_id,
        EPOCH_HEADER: str(epoch) if epoch else None,
    }
    return {name: value for name, value in headers.items() if value is not None}


@asynccontextmanager
async def connect(
    url: str,
    headers: dict[str, str],
    on_response: Callable[[httpx2.Response], Awaitable[None]] | None = None,
) -> AsyncGenerator[Client]:
    hooks = {"response": [on_response]} if on_response else {}
    # Without the proxy settings of the shell: the servers are on this computer.
    async with (
        httpx2.AsyncClient(headers=headers, timeout=30, trust_env=False, event_hooks=hooks) as http,
        Client(streamable_http_client(url, http_client=http)) as client,
    ):
        yield client


async def _call(
    url: str,
    server: ServerName,
    tokens: TokenSource,
    tool: str,
    *,
    actor: Actor | None = None,
    job_id: UUID | None = None,
    epoch: int = 0,
    **arguments: object,
) -> Any:
    for _ in range(2):
        token = await tokens.token(server)
        if actor is not None and actor.subject != token.actor.subject:
            raise SignInNeeded(f"This sign-in is of {token.actor.name}, not of {actor.name}.")
        try:
            result = await _call_once(
                url, request_headers(token, job_id, epoch=epoch), tool, arguments
            )
        except _TokenRefused:
            # Keycloak may have a new key since. Nothing was done yet, so it's safe to ask again.
            tokens.drop(server, token)
        else:
            return _answer(tool, result)
    raise ToolCallFailed(f"The server at {url} refuses the sign-in of {token.actor.name}.")


class _TokenRefused(Exception):
    pass


async def _call_once(
    url: str, headers: dict[str, str], tool: str, arguments: dict[str, object]
) -> CallToolResult:
    statuses: list[int] = []

    async def note_status(response: httpx2.Response) -> None:
        statuses.append(response.status_code)

    result: CallToolResult | None = None
    try:
        async with connect(url, headers, note_status) as client:
            result = await client.call_tool(tool, arguments)
    except* httpx2.TransportError as errors:
        raise ServerUnreachable(f"The server at {url} doesn't answer.") from errors
    except* MCPError as errors:  # it doesn't say which status it was
        if 401 in statuses:
            raise _TokenRefused from errors
        if 503 in statuses:
            raise ServerUnreachable(
                f"The server at {url} can't check sign-ins now. Is Keycloak running?"
            ) from errors
        raise ToolCallFailed(f"{tool} failed: the server at {url} refused it.") from errors
    # Out here, because the connection wraps whatever is raised inside it in an ExceptionGroup.
    assert result is not None
    return result


def _answer(tool: str, result: CallToolResult) -> Any:
    answer = in_every_text(as_written, result.structured_content or {})
    if not result.is_error:
        return answer
    if answer.get("refused") in get_args(RefusalCode):
        raise Refused(answer["refused"], str(answer.get("message")))
    said = " ".join(block.text for block in result.content if isinstance(block, TextContent))
    raise ToolCallFailed(f"{tool} failed: {said}")


class McpFilings:
    """What the program itself needs to know about filings. The agent reads their text. With a
    ``job_id``, the audit log says which job the calls were for."""

    def __init__(self, url: str, tokens: TokenSource, job_id: UUID | None = None) -> None:
        self._url = url
        self._tokens = tokens
        self._job_id = job_id

    async def list_filings(self, loan_id: str) -> Sequence[Filing]:
        answer = await _call(
            self._url,
            "filings",
            self._tokens,
            "list_filings",
            job_id=self._job_id,
            loan_id=loan_id,
        )
        return TypeAdapter(list[Filing]).validate_python(answer["result"])

    async def has_quote(self, loan_id: str, document_id: str, section_id: str, quote: str) -> bool:
        answer = await _call(
            self._url,
            "filings",
            self._tokens,
            "has_quote",
            job_id=self._job_id,
            loan_id=loan_id,
            document_id=document_id,
            section_id=section_id,
            quote=quote,
        )
        return bool(answer["result"])

    async def flag_sections(
        self, loan_id: str, document_id: str, terms: Sequence[TermDefinition]
    ) -> FilingFlags:
        answer = await _call(
            self._url,
            "filings",
            self._tokens,
            "flag_sections",
            job_id=self._job_id,
            loan_id=loan_id,
            document_id=document_id,
            terms=[term.model_dump(mode="json") for term in terms],
        )
        return FilingFlags.model_validate(answer)


class _McpChangeSets:
    """Reads proposals from the loan book server, for one person. ``job_id`` is as above."""

    def __init__(self, url: str, tokens: TokenSource, job_id: UUID | None = None) -> None:
        self._url = url
        self._tokens = tokens
        self._job_id = job_id

    async def get_change_sets(
        self, loan_id: str, *, status: SetStatus | None = None
    ) -> Sequence[ChangeSet]:
        answer = await _call(
            self._url,
            "loanbook",
            self._tokens,
            "get_change_sets",
            job_id=self._job_id,
            loan_id=loan_id,
            status=status,
        )
        return TypeAdapter(list[ChangeSet]).validate_python(answer["result"])


class McpJobBook(_McpChangeSets):
    """A JobBook over the loan book server, for the person who started the job."""

    async def get_tracked_terms(self, loan_id: str) -> TrackedTerms:
        answer = await _call(
            self._url,
            "loanbook",
            self._tokens,
            "list_term_definitions",
            job_id=self._job_id,
            loan_id=loan_id,
        )
        return TrackedTerms.model_validate(answer)

    async def start_run(self, actor: Actor, job_id: UUID, loan_id: str, epoch: int) -> None:
        await _call(
            self._url,
            "loanbook",
            self._tokens,
            "start_run",
            actor=actor,
            job_id=job_id,
            epoch=epoch,
            loan_id=loan_id,
        )

    async def withdraw_change_set(
        self, actor: Actor, job_id: UUID, loan_id: str, document_id: str, *, epoch: int = 0
    ) -> ChangeSet:
        answer = await _call(
            self._url,
            "loanbook",
            self._tokens,
            "withdraw_change_set",
            actor=actor,
            job_id=job_id,
            epoch=epoch,
            loan_id=loan_id,
            document_id=document_id,
        )
        return ChangeSet.model_validate(answer)


class McpApprovalBook(_McpChangeSets):
    """An ApprovalBook over the loan book server, for one person."""

    async def decide_change_set(self, actor: Actor, decision: Decision) -> DecisionResult:
        answer = await _call(
            self._url,
            "loanbook",
            self._tokens,
            "decide_change_set",
            actor=actor,
            decision=json.loads(decision.model_dump_json()),
        )
        return DecisionResult.model_validate(answer)

    async def renew_change_set(self, actor: Actor, change_set_id: UUID) -> ChangeSet:
        answer = await _call(
            self._url,
            "loanbook",
            self._tokens,
            "renew_change_set",
            actor=actor,
            change_set_id=str(change_set_id),
        )
        return ChangeSet.model_validate(answer)
