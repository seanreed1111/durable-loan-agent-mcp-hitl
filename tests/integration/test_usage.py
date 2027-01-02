"""What each reply cost adds up to what the Agent SDK says the session cost."""

from collections.abc import Iterable
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from claude_agent_sdk import InMemorySessionStore, Message, ResultMessage, SystemMessage

from loan_desk.agent import scripted_api
from loan_desk.agent.options import MODEL
from loan_desk.agent.scripted_api import ScriptedApi, say
from loan_desk.agent.usage import PRICES, Tokens, UsageMeter
from loan_desk.clock import SystemClock
from loan_desk.ports import ModelUse
from tests.integration.agent_support import FakeFilings, options_for, run
from tests.integration.test_sdk_facts import Reader

pytestmark = pytest.mark.integration


def _measure(messages: list[Message]) -> list[ModelUse]:
    meter = UsageMeter(MODEL, SystemClock())
    return [use for m in messages if (use := meter.read(m, "a16")) is not None]


def _total(messages: list[Message]) -> Decimal:
    last = [m.total_cost_usd for m in messages if isinstance(m, ResultMessage)][-1]
    return Decimal(str(last)).quantize(Decimal("0.000001"))


async def test_replies_add_up_to_the_sdks_total_over_several_turns(tmp_path: Path) -> None:
    model = Reader(2)
    with ScriptedApi(model) as api:
        async with FakeFilings().serve() as servers:
            messages = await run(options_for(api.url, servers, tmp_path), "one", "two")
    uses = _measure(messages)
    # Without a rest: our prices are the SDK's prices.
    assert len(uses) == len(api.requests) == 4
    assert all(use.message_id and use.model == MODEL for use in uses)
    assert sum(use.usd for use in uses) == _total(messages) > 0


async def test_the_rows_add_up_with_a_compaction_and_with_a_resumed_session(
    tmp_path: Path,
) -> None:
    model, session_id = Reader(14), str(uuid4())
    options: dict[str, Any] = {
        "env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "100000"},
        "session_store": InMemorySessionStore(),
        "session_store_flush": "eager",
    }
    with ScriptedApi(model) as api:
        async with FakeFilings().serve() as servers:
            first = await run(
                options_for(api.url, servers, tmp_path, session_id=session_id, **options), "go"
            )
            model.left = 2
            resumed = await run(
                options_for(api.url, servers, tmp_path, resume=session_id, **options), "go on"
            )
    for messages in (first, resumed):
        uses = _measure(messages)
        assert sum(use.usd for use in uses) == _total(messages) > 0
        for kind in ("input_tokens", "output_tokens", "cache_read_tokens"):
            names = {
                "input_tokens": "inputTokens",
                "output_tokens": "outputTokens",
                "cache_read_tokens": "cacheReadInputTokens",
            }
            result = [m for m in messages if isinstance(m, ResultMessage)][-1]
            by_sdk = sum(m.get(names[kind], 0) for m in (result.model_usage or {}).values())
            assert sum(getattr(use, kind) for use in uses) == by_sdk

    # A run that is killed after the compaction never gets its total. The estimate is there then.
    end = next(i for i, m in enumerate(first) if _is_compaction(m))
    until_then = _measure(first[: end + 1])
    assert (until_then[-1].message_id or "").startswith("compaction-")
    real = _total(first) - sum(u.usd for u in _measure(first) if (u.message_id or "")[:4] == "msg_")
    assert real <= until_then[-1].usd <= 2 * real


@pytest.mark.parametrize(
    "tokens",
    [
        Tokens(input=30_000, cache_write=30_000, cache_read=40_000, output=1_000),
        Tokens(input=30_000, cache_write=30_000, cache_read=40_001, output=1_000),
    ],
    ids=["a prompt of 100,000", "one token more"],
)
@pytest.mark.parametrize("model", PRICES)
async def test_every_price_is_the_sdks_price(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, tokens: Tokens
) -> None:
    """One of the models costs more once the prompt is over 100,000 tokens."""
    real = scripted_api._events

    def events(*arguments: Any) -> Iterable[dict[str, Any]]:
        for event in real(*arguments):
            if event["type"] == "message_start":
                event["message"]["usage"] = {
                    "input_tokens": tokens.input,
                    "cache_creation_input_tokens": tokens.cache_write,
                    "cache_read_input_tokens": tokens.cache_read,
                    "output_tokens": 1,
                }
            elif event["type"] == "message_delta":
                event["usage"] = {"output_tokens": tokens.output}
            yield event

    monkeypatch.setattr(scripted_api, "_events", events)
    with ScriptedApi(lambda _: [say("done")]) as api:
        async with FakeFilings().serve() as servers:
            messages = await run(options_for(api.url, servers, tmp_path, model=model), "go")
    assert len(api.requests) == 1
    assert _total(messages) == tokens.cost(model).quantize(Decimal("0.000001"))


def _is_compaction(message: Message) -> bool:
    return isinstance(message, SystemMessage) and message.subtype == "compact_boundary"
