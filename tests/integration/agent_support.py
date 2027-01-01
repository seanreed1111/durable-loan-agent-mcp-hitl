"""For the tests that start the real Claude Code CLI against a scripted model."""

import json
import re
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, InMemorySessionStore, Message
from mcp.server.mcpserver import Context, MCPServer

from loan_desk.agent.launcher import write_launcher
from loan_desk.agent.options import ModelConnection, ServerUrls, agent_options
from loan_desk.agent.prompts import SYSTEM_PROMPT
from loan_desk.agent.scripted_api import Block, Request, count_tokens
from loan_desk.auth.scopes import ServerName
from loan_desk.loanbook.models import Actor
from loan_desk.mcp_servers.serving import listen
from loan_desk.ports import JobRun, Session, Token
from tests.support import ALICE, LOAN, AnythingGoes
from tests.support.tokens import tokens_of

FAKE_KEY = "sk-ant-FAKEFAKEFAKE-scripted-model"
READ = "mcp__filings__read_section"
COMPACT_WINDOW = 100_000  # as in the settings
LONG_TEXT = "lorem ipsum dolor " * 1500


class FakeFilings:
    """A server with one tool under a name that the agent may use, to test the CLI alone."""

    def __init__(self) -> None:
        self.versions: list[str | None] = []

    async def on_call(self, number: int) -> str:
        return f"Section {number}. {LONG_TEXT}"

    @asynccontextmanager
    async def serve(self) -> AsyncGenerator[ServerUrls]:
        server = MCPServer("filings", log_level=None)

        @server.tool(structured_output=False)
        async def read_section(n: int, ctx: Context) -> str:
            """Read one section."""
            self.versions.append(ctx.protocol_version)
            return await self.on_call(n)

        async with listen(server.streamable_http_app(stateless_http=True)) as url:
            yield ServerUrls(filings=url, loan_book=url)


def options_for(
    api_url: str,
    servers: ServerUrls,
    folder: Path,
    *,
    actor: Actor = ALICE,
    loan_id: str = LOAN,
    job_id: UUID | None = None,
    epoch: int = 0,
    tokens: dict[ServerName, Token] | None = None,
    system_prompt: str = SYSTEM_PROMPT,
    env: dict[str, str] | None = None,
    **changes: Any,
) -> ClaudeAgentOptions:
    """The project's own options, for one run in a new configuration folder."""
    working_folder = folder / "agent"
    working_folder.mkdir(exist_ok=True)
    config_folder = folder / f"config-{uuid4().hex[:8]}"
    config_folder.mkdir()
    options = agent_options(
        ModelConnection(base_url=api_url, api_key=FAKE_KEY),
        servers,
        JobRun(actor, job_id or uuid4(), loan_id, epoch),
        tokens or tokens_of(actor),
        AnythingGoes(),
        session=Session(uuid4(), is_resumed=False),
        transcripts=InMemorySessionStore(),
        working_folder=working_folder,
        config_folder=config_folder,
        compact_window=COMPACT_WINDOW,
        system_prompt=system_prompt,
    )
    if "resume" in changes:
        changes["session_id"] = None
    env = {**options.env, **(env or {})}
    return replace(options, env=env, cli_path=write_launcher(config_folder, env), **changes)


async def run(options: ClaudeAgentOptions, *prompts: str) -> list[Message]:
    messages: list[Message] = []
    async with ClaudeSDKClient(options) as client:
        for prompt in prompts:
            await client.query(prompt)
            messages += [message async for message in client.receive_response()]
    return messages


def tool_results(request: Request) -> list[Block]:
    return [
        block
        for message in request["messages"]
        if message["role"] == "user" and isinstance(message["content"], list)
        for block in message["content"]
        if block["type"] == "tool_result"
    ]


def added_text(request: Request) -> list[str]:
    """Every text that isn't a tool's, a model's included, in order."""
    return [
        block["text"]
        for message in request["messages"]
        for block in _content(message)
        if block["type"] == "text"
    ]


def _content(message: dict[str, Any]) -> list[Block]:
    content = message["content"]
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


class FullAfter:
    """Counts a conversation as too long once: at the first call of one tool, or the first for one
    filing, or a later one. Claude Code shortens it then, before the model hears the tool's answer.
    It can't do that after the very first call, because there is nothing to sum up yet."""

    def __init__(self, tool: str, document_id: str | None = None, *, call: int = 1) -> None:
        self._left = call
        self._tool = tool
        self._document_id = document_id
        self.has_been = False

    def __call__(self, request: Request, turn: list[Block]) -> int:
        said = "\n".join(added_text(request))
        filing = (re.findall(r"^Filing: (\S+)$", said, re.MULTILINE) or [None])[-1]
        is_it = any(block.get("name") == self._tool for block in turn)
        if is_it and not self.has_been and self._document_id in (None, filing):
            self._left -= 1
            if not self._left:
                self.has_been = True
                return 90_000
        return count_tokens(request, turn)


def blocks(request: Request) -> list[str]:
    """The request in the order that the API caches it: tools, system prompt, conversation.

    Cache marks move as the conversation grows and don't change what is cached. The CLI's billing
    line depends on the first message, and the API leaves it out as well.
    """
    found: list[tuple[str, Any]] = [("tool", tool) for tool in request["tools"]]
    found += [
        ("system", block)
        for block in request["system"]
        if not block["text"].startswith("x-anthropic-billing-header")
    ]
    for message in request["messages"]:
        found += [(message["role"], block) for block in _content(message)]
    return [json.dumps([kind, _without_marks(block)]) for kind, block in found]


def _without_marks(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _without_marks(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_without_marks(item) for item in value]
    return value


def cache_marks(value: Any) -> list[dict[str, str]]:
    if isinstance(value, dict):
        own = [value["cache_control"]] if "cache_control" in value else []
        return own + [mark for item in value.values() for mark in cache_marks(item)]
    if isinstance(value, list):
        return [mark for item in value for mark in cache_marks(item)]
    return []


def begins_with(later: Sequence[str], earlier: Sequence[str]) -> bool:
    return list(later[: len(earlier)]) == list(earlier)
