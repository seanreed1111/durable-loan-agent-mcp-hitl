"""What the program adds when Claude Code shortens a conversation. That Claude Code does call these,
and when, is in tests/integration/test_sdk_facts.py."""

import asyncio
from collections.abc import Mapping
from typing import Any, cast

from claude_agent_sdk.types import HookContext, HookInput

from loan_desk.agent.compaction import KEEP, PUT_BACK, compaction_hooks
from tests.support import AnythingGoes


class Conversation(AnythingGoes):
    def __init__(self, *fails: bool) -> None:
        self._fails = list(fails)
        self._hooks: Mapping[Any, Any] = compaction_hooks(self)

    async def job_state(self) -> str:
        await asyncio.sleep(0)
        if self._fails and self._fails.pop(0):
            raise ConnectionError("The database is away.")
        return "THE-STATE"

    async def reaches(self, event: str) -> str | None:
        """What the model gets to read when this happens."""
        (matcher,) = self._hooks[event]
        (hook,) = matcher.hooks
        call = cast(HookInput, {"hook_event_name": event})
        answer = await hook(call, None, HookContext(signal=None))
        if not answer:
            return None
        if "systemMessage" in answer:
            return answer["systemMessage"]
        assert answer["hookSpecificOutput"]["hookEventName"] == event
        return answer["hookSpecificOutput"]["additionalContext"]


async def test_the_state_comes_once_right_after_a_compaction() -> None:
    talk = Conversation()
    for _ in range(2):
        assert await talk.reaches("PostToolUse") is None
        assert await talk.reaches("PreCompact") == KEEP
        assert await talk.reaches("SessionStart") == f"{PUT_BACK}\n\nTHE-STATE"
        assert await talk.reaches("PostToolUse") is None
        assert await talk.reaches("PostToolUseFailure") is None


async def test_nothing_is_added_if_claude_code_couldnt_shorten_it() -> None:
    """The model still has all of the conversation, and is told nothing else."""
    talk = Conversation()
    await talk.reaches("PreCompact")
    assert await talk.reaches("PostToolUse") is None
    assert await talk.reaches("PostToolUseFailure") is None


async def test_if_that_fails_the_next_tool_call_brings_it() -> None:
    talk = Conversation(True, True)
    await talk.reaches("PreCompact")
    assert await talk.reaches("SessionStart") is None
    assert await talk.reaches("PostToolUse") is None  # it can't be reached yet
    both = await asyncio.gather(talk.reaches("PostToolUseFailure"), talk.reaches("PostToolUse"))
    assert both == [f"{PUT_BACK}\n\nTHE-STATE", None]  # two calls at once bring it once


def test_only_a_compaction_counts_as_a_new_start() -> None:
    (matcher,) = compaction_hooks(AnythingGoes())[cast(Any, "SessionStart")]
    assert matcher.matcher == "compact"
