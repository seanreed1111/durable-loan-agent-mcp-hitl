"""The programs' side of the MCP servers: the same tools that the agent uses, as typed calls.

The agent calls its tools through Claude Code. The program around it, and the person who approves,
go through here.
"""

import json
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from typing import Any, get_args
from uuid import UUID

import httpx2
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import CallToolResult, TextContent
from pydantic import TypeAdapter

from loan_desk.loanbook.models import (
    Actor,
    ChangeSet,
    Decision,
    DecisionResult,
    RefusalCode,
    Refused,
    SetStatus,
)
from loan_desk.mcp_servers.filing_text import as_written, in_every_text
from loan_desk.mcp_servers.identity import JOB_HEADER, USER_HEADER, encoded_name
from loan_desk.ports import Filing


class ToolCallFailed(Exception):
    """A server couldn't do what it was asked, for a reason that isn't one of its rules."""


def identity_headers(actor: Actor, job_id: UUID | None = None) -> dict[str, str]:
    headers = {USER_HEADER: encoded_name(actor.name)}
    return headers if job_id is None else {**headers, JOB_HEADER: str(job_id)}


@asynccontextmanager
async def connect(url: str, headers: dict[str, str]) -> AsyncGenerator[Client]:
    # Without the proxy settings of the shell: the servers are on this computer.
    async with (
        httpx2.AsyncClient(headers=headers, timeout=30, trust_env=False) as http,
        Client(streamable_http_client(url, http_client=http)) as client,
    ):
        yield client


async def _call(url: str, actor: Actor, tool: str, **arguments: object) -> Any:
    async with connect(url, identity_headers(actor)) as client:
        result = await client.call_tool(tool, arguments)
    # Out here, because the connection wraps whatever is raised inside it in an ExceptionGroup.
    return _answer(tool, result)


def _answer(tool: str, result: CallToolResult) -> Any:
    answer = in_every_text(as_written, result.structured_content or {})
    if not result.is_error:
        return answer
    if answer.get("refused") in get_args(RefusalCode):
        raise Refused(answer["refused"], str(answer.get("message")))
    said = " ".join(block.text for block in result.content if isinstance(block, TextContent))
    raise ToolCallFailed(f"{tool} failed: {said}")


class McpFilings:
    """What the program itself needs to know about filings. The agent reads their text."""

    def __init__(self, url: str, caller: Actor) -> None:
        self._url = url
        self._caller = caller

    async def list_filings(self, loan_id: str) -> Sequence[Filing]:
        answer = await _call(self._url, self._caller, "list_filings", loan_id=loan_id)
        return TypeAdapter(list[Filing]).validate_python(answer["result"])


class McpApprovalBook:
    """An ApprovalBook over the loan book server, for one person."""

    def __init__(self, url: str, caller: Actor) -> None:
        self._url = url
        self._caller = caller

    async def get_change_sets(
        self, loan_id: str, *, status: SetStatus | None = None
    ) -> Sequence[ChangeSet]:
        answer = await _call(
            self._url, self._caller, "get_change_sets", loan_id=loan_id, status=status
        )
        return TypeAdapter(list[ChangeSet]).validate_python(answer["result"])

    async def decide_change_set(self, actor: Actor, decision: Decision) -> DecisionResult:
        if actor.subject != self._caller.subject:
            raise ValueError("This connection belongs to somebody else.")
        answer = await _call(
            self._url,
            self._caller,
            "decide_change_set",
            decision=json.loads(decision.model_dump_json()),
        )
        return DecisionResult.model_validate(answer)
