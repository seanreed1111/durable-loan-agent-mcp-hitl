"""What the project relies on in the Agent SDK and the Claude Code CLI, and can't read in a manual.

Each of these was found out by trying. An upgrade that changes one fails here, and not in the
middle of a job. The model is scripted, so they cost nothing.
"""

import asyncio
import contextlib
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    HookMatcher,
    InMemorySessionStore,
    ResultMessage,
    SystemMessage,
)
from claude_agent_sdk.types import HookContext, HookEvent, HookInput, HookJSONOutput
from mcp.server.mcpserver.exceptions import ToolError

from loan_desk.agent.compaction import PUT_BACK
from loan_desk.agent.scripted import asks_for_summary
from loan_desk.agent.scripted_api import ApiError, Block, Request, ScriptedApi, call, say
from loan_desk.jobs.filing_loop import LONGEST_REMINDER
from tests.integration.agent_process import FileSessionStore
from tests.integration.agent_support import (
    READ,
    FakeFilings,
    FullAfter,
    added_text,
    begins_with,
    blocks,
    options_for,
    run,
    tool_results,
)
from tests.support import ALICE, ROOT
from tests.support.tokens import tokens_of

pytestmark = pytest.mark.integration


class Reader:
    """A model that reads a number of sections, then stops."""

    def __init__(self, sections: int) -> None:
        self.left = sections
        self.read = 0

    def __call__(self, request: Request) -> list[Block]:
        if asks_for_summary(request):
            return [say("<summary>Sections were read. Carry on.</summary>")]
        if not self.left:
            return [say("done")]
        self.left -= 1
        self.read += 1
        return [call(READ, n=self.read)]


async def test_the_cli_speaks_the_current_mcp_revision(tmp_path: Path) -> None:
    filings = FakeFilings()
    with ScriptedApi(Reader(1)) as api:
        async with filings.serve() as servers:
            messages = await run(options_for(api.url, servers, tmp_path), "go")
    assert filings.versions == ["2026-07-28"]
    (start,) = [m for m in messages if isinstance(m, SystemMessage) and m.subtype == "init"]
    assert start.data["claude_code_version"] == "2.1.358"


@pytest.mark.skipif(not Path("/proc").exists(), reason="reads Linux's process list")
async def test_a_header_value_stays_out_of_the_process_list(tmp_path: Path) -> None:
    tokens, seen = tokens_of(ALICE), list[str]()

    class Looking(FakeFilings):
        async def on_call(self, number: int) -> str:
            seen.extend(line for line in _command_lines() if str(tmp_path) in line)
            return "found"

    with ScriptedApi(Reader(1)) as api:
        async with Looking().serve() as servers:
            options = options_for(
                api.url,
                servers,
                tmp_path,
                tokens=tokens,
                extra_args={"debug-file": f"{tmp_path}/d"},
            )
            await run(options, "go")
    lines = [line for line in seen if "Authorization" in line]
    assert lines  # the configuration is on the command line, so this test can see a leak
    for token in tokens.values():
        assert all(token.value.get_secret_value() not in line for line in lines)
    assert all("${DESK_FILINGS_HEADER_AUTHORIZATION}" in line for line in lines)


def _command_lines() -> list[str]:
    found: list[str] = []
    for process in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):  # it ended in the meantime
            line = (process / "cmdline").read_bytes()
            found.append(line.replace(b"\0", b" ").decode(errors="replace"))
    return found


async def test_compaction_can_be_forced_steered_and_resumed(tmp_path: Path) -> None:
    """In one run, because it takes about 70,000 tokens of text to get there."""
    compacted = 0
    sources: list[str] = []

    async def before(_: HookInput, __: str | None, ___: HookContext) -> HookJSONOutput:
        nonlocal compacted
        compacted += 1
        return {"systemMessage": "KEEP-THE-DATES"}

    async def after(start: HookInput, _: str | None, __: HookContext) -> HookJSONOutput:
        sources.append(str(start.get("source")))
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": "JOB-STATE-AT-ONCE",
            }
        }

    async def after_tool(_: HookInput, __: str | None, ___: HookContext) -> HookJSONOutput:
        if not compacted:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": "JOB-STATE-AGAIN",
            }
        }

    model, store, session_id = Reader(14), InMemorySessionStore(), str(uuid4())
    with ScriptedApi(model) as api:
        async with FakeFilings().serve() as servers:
            options: dict[str, Any] = {
                "env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "100000"},
                "session_store": store,
                "session_store_flush": "eager",
                "hooks": {
                    "PreCompact": [HookMatcher(hooks=[before])],
                    "SessionStart": [HookMatcher(matcher="compact", hooks=[after])],
                    "PostToolUse": [HookMatcher(hooks=[after_tool])],
                },
            }
            first = await run(
                options_for(api.url, servers, tmp_path, session_id=session_id, **options), "go"
            )
            requests = list(api.requests)
            model.left = 14
            again = await run(
                options_for(api.url, servers, tmp_path, resume=session_id, **options), "go on"
            )

    (boundary,) = _boundaries(first)
    assert boundary["pre_tokens"] > 60_000 > 20_000 > boundary["post_tokens"]
    (summary,) = [i for i, request in enumerate(requests) if asks_for_summary(request)]
    assert "KEEP-THE-DATES" in json.dumps(requests[summary])  # not documented anywhere
    # It asks for the summary at the end of the same conversation, so the cache is used once more.
    # Its last message is the tool result that the request before is still waiting for.
    assert begins_with(blocks(requests[summary]), blocks(requests[summary - 1]))
    # What this hook adds is in the first request after the compaction. The SDK's list of events
    # doesn't have it. What a hook adds after a tool call gets there one request later.
    assert set(sources) == {"compact"}
    assert "JOB-STATE-AT-ONCE" in json.dumps(requests[summary + 1])
    assert "JOB-STATE-AGAIN" not in json.dumps(requests[summary + 1])
    assert "JOB-STATE-AGAIN" in json.dumps(requests[summary + 2])

    assert _boundaries(again)  # the resumed session, in a new process, compacts again
    for messages in (first, again):
        (result,) = [m for m in messages if isinstance(m, ResultMessage)]
        assert (result.subtype, result.result) == ("success", "done")
        assert result.session_id == session_id


@pytest.mark.parametrize("length", [9_900, 10_100])
async def test_a_hook_can_add_ten_thousand_characters_and_no_more(
    tmp_path: Path, length: int
) -> None:
    """Of a longer text, the model gets the beginning and the name of a file, which the agent can't
    read. LONGEST_REMINDER in jobs/filing_loop.py has to stay below this."""
    added = f"BEGIN{'x' * (length - 8)}END"

    async def after(_: HookInput, __: str | None, ___: HookContext) -> HookJSONOutput:
        return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": added}}

    with ScriptedApi(Reader(4), FullAfter(READ, call=3)) as api:
        async with FakeFilings().serve() as servers:
            hooks = {"SessionStart": [HookMatcher(matcher="compact", hooks=[after])]}
            await run(options_for(api.url, servers, tmp_path, hooks=hooks), "go")
    (first, *_) = [i for i, request in enumerate(api.requests) if asks_for_summary(request)]
    said = "\n".join(added_text(api.requests[first + 1]))
    assert "BEGIN" in said
    assert ("END" in said) is (length < 10_000)
    assert length > LONGEST_REMINDER + len(PUT_BACK)


async def test_a_call_that_a_hook_refuses_reaches_no_hook_after_it(tmp_path: Path) -> None:
    """So what is put back after a compaction can't wait for a tool call alone. One that fails
    reaches another hook than one that works."""
    seen: list[str] = []

    async def note(call: HookInput, _: str | None, __: HookContext) -> HookJSONOutput:
        seen.append(call["hook_event_name"])
        if seen == ["PreToolUse"]:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "no",
                }
            }
        return {}

    class Failing(FakeFilings):
        async def on_call(self, number: int) -> str:
            if number == 2:
                raise ToolError("This one fails.")
            return "found"

    events: tuple[HookEvent, ...] = ("PreToolUse", "PostToolUse", "PostToolUseFailure")
    with ScriptedApi(Reader(3)) as api:
        async with Failing().serve() as servers:
            hooks = {event: [HookMatcher(hooks=[note])] for event in events}
            await run(options_for(api.url, servers, tmp_path, hooks=hooks), "go")
    assert seen == [
        "PreToolUse",
        *("PreToolUse", "PostToolUseFailure"),
        *("PreToolUse", "PostToolUse"),
    ]


def _boundaries(messages: list) -> list[dict]:
    return [
        message.data["compact_metadata"]
        for message in messages
        if isinstance(message, SystemMessage) and message.subtype == "compact_boundary"
    ]


async def test_after_a_kill_inside_a_tool_call_the_model_hears_that_it_isnt_known(
    tmp_path: Path,
) -> None:
    """The call may have been carried out or not. So every write has to be safe to repeat."""
    started = asyncio.Event()

    class Slow(FakeFilings):
        async def on_call(self, number: int) -> str:
            started.set()
            await asyncio.sleep(60)  # cancelled when the agent is gone
            return "done"

    session_id = str(uuid4())
    with ScriptedApi(Reader(1)) as api:
        async with Slow().serve() as servers:
            arguments = {
                "api": api.url,
                "filings": servers.filings,
                **{f"{s}_token": t.value.get_secret_value() for s, t in tokens_of(ALICE).items()},
                "loan_book": servers.loan_book,
                "folder": str(tmp_path),
                "job_id": str(uuid4()),
                "session_id": session_id,
                "prompt": "go",
            }
            process = await asyncio.create_subprocess_exec(
                *(sys.executable, "-m", "tests.integration.agent_process", json.dumps(arguments)),
                cwd=ROOT,
                start_new_session=True,
            )
            await asyncio.wait_for(started.wait(), 30)
            stored = tmp_path / "session.jsonl"  # gets the call shortly after the server does
            await _until(lambda: stored.exists() and '"tool_use"' in stored.read_text())
            os.killpg(process.pid, signal.SIGKILL)
            await process.wait()

            before = len(api.requests)
            options = options_for(
                api.url,
                servers,
                tmp_path,
                resume=session_id,
                session_store=FileSessionStore(tmp_path / "session.jsonl"),
            )
            messages = await run(options, "go on")
    (result,) = tool_results(api.requests[before])
    assert "unknown" in json.dumps(result).lower(), result
    assert [m.result for m in messages if isinstance(m, ResultMessage)] == ["done"]


async def _until(condition) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)


async def test_a_resumed_session_keeps_its_start_even_with_more_effort(tmp_path: Path) -> None:
    model, store, session_id = Reader(1), InMemorySessionStore(), str(uuid4())
    with ScriptedApi(model) as api:
        async with FakeFilings().serve() as servers:
            await run(
                options_for(api.url, servers, tmp_path, session_id=session_id, session_store=store),
                "first",
            )
            last = blocks(api.requests[-1])
            before = len(api.requests)
            await run(
                options_for(
                    api.url,
                    servers,
                    tmp_path,
                    resume=session_id,
                    session_store=store,
                    effort="high",
                ),
                "second",
            )
    resumed = api.requests[before]
    assert begins_with(blocks(resumed), last)
    levels = [m["output_config"]["effort"] for m in resumed["messages"] if "output_config" in m]
    assert levels == ["medium", "high"]


async def test_running_out_of_credit_is_reported_at_once_and_the_session_goes_on_later(
    tmp_path: Path,
) -> None:
    has_credit = False

    def model(request: Request) -> list[Block] | ApiError:
        if has_credit:
            return [say("done")]
        return ApiError(400, message="Your credit balance is too low to access the Anthropic API.")

    store, session_id = InMemorySessionStore(), str(uuid4())
    with ScriptedApi(model) as api:
        async with FakeFilings().serve() as servers:
            messages = await run(
                options_for(api.url, servers, tmp_path, session_id=session_id, session_store=store),
                "go",
            )
            assert len(api.requests) == 1  # no second try
            errors = [m.error for m in messages if isinstance(m, AssistantMessage)]
            assert errors == ["billing_error"]
            has_credit = True
            messages = await run(
                options_for(api.url, servers, tmp_path, resume=session_id, session_store=store),
                "go on",
            )
    assert [m.result for m in messages if isinstance(m, ResultMessage)] == ["done"]
