"""Works out what each model reply cost, from the messages of the Agent SDK.

The SDK reports a cost only at the end of a turn, and a run that is stopped before that never
reports it. So this counts every reply when it ends. Only one that is cut off in the middle, by a
cancel or a kill, is missing. Three things need care:

- The token count on the SDK's reply message is a placeholder. The real one is in the stream events.
- Summing up a conversation that has grown too long is a model call that shows up as no reply. It
  is estimated when it happens.
- The SDK's total is for the whole session so far. What it has more, or less, than was counted here
  becomes a row of its own. So the rows always add up to the SDK's total.
"""

import time
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, NamedTuple

from claude_agent_sdk import Message, ResultMessage, SystemMessage
from claude_agent_sdk.types import StreamEvent

from loan_desk.ports import Clock, ModelUse


class Price(NamedTuple):
    """US dollars for a million tokens, for a prompt cache that lasts five minutes."""

    input: Decimal
    output: Decimal
    cache_write: Decimal
    cache_read: Decimal


# From Anthropic's price list in December 2026. A test compares them with what the SDK charges.
PRICES = {
    "claude-opus-5-5": Price(Decimal(4), Decimal(20), Decimal(5), Decimal("0.20")),
    "claude-sonnet-5-6": Price(Decimal(2), Decimal(10), Decimal("2.50"), Decimal("0.10")),
    "claude-haiku-5-5": Price(Decimal("0.10"), Decimal("0.50"), Decimal("0.125"), Decimal("0.01")),
}
# What a request costs, the answer included, once its prompt is longer than that.
LONG_PROMPT_TOKENS = 100_000
LONG_PROMPT_PRICES = {
    "claude-haiku-5-5": Price(Decimal("0.50"), Decimal("2.50"), Decimal("0.625"), Decimal("0.05")),
}


class Tokens(NamedTuple):
    input: int = 0
    output: int = 0
    cache_write: int = 0
    cache_read: int = 0

    @classmethod
    def of(cls, usage: Mapping[str, Any]) -> "Tokens":
        """From the usage in an API reply. A count that isn't given is none."""
        return cls(
            usage.get("input_tokens") or 0,
            usage.get("output_tokens") or 0,
            usage.get("cache_creation_input_tokens") or 0,
            usage.get("cache_read_input_tokens") or 0,
        )

    def plus(self, other: "Tokens", times: int = 1) -> "Tokens":
        return Tokens(*(a + times * b for a, b in zip(self, other, strict=True)))

    @property
    def prompt(self) -> int:
        return self.input + self.cache_write + self.cache_read

    def cost(self, model: str) -> Decimal:
        """Of one request. An unknown model counts as the dearest one, so that a limit is never
        missed."""
        prices = PRICES | (LONG_PROMPT_PRICES if self.prompt > LONG_PROMPT_TOKENS else {})
        price = next((p for name, p in prices.items() if model.startswith(name)), None)
        price = price or max(prices.values(), key=lambda p: p.output)
        return sum((n * p for n, p in zip(self, price, strict=True)), Decimal(0)) / 1_000_000


class UsageMeter:
    """For one session. Give it every message, and it says what was used."""

    def __init__(self, model: str, clock: Clock) -> None:
        self._model = model
        self._clock = clock
        self._counted = Tokens()
        self._usd = Decimal(0)
        self._message_id = ""
        self._usage: dict[str, Any] = {}
        self._begin()

    def read(self, message: Message, document_id: str) -> ModelUse | None:
        if isinstance(message, StreamEvent):
            return self._read_event(message.event, document_id)
        if isinstance(message, SystemMessage) and message.subtype == "compact_boundary":
            return self._read_compaction(message.data, document_id)
        if isinstance(message, ResultMessage):
            return self._read_total(message, document_id)
        return None

    def _begin(self) -> None:
        self._started_at = self._clock.now()
        self._timer = time.monotonic()

    def _read_event(self, event: Mapping[str, Any], document_id: str) -> ModelUse | None:
        if event["type"] == "message_start":
            self._begin()
            self._message_id = event["message"]["id"]
            self._model = event["message"]["model"]
            self._usage = dict(event["message"]["usage"])
        elif event["type"] == "message_delta":
            self._usage |= {k: v for k, v in event.get("usage", {}).items() if v is not None}
        elif event["type"] == "message_stop":
            return self._count(self._message_id, document_id, Tokens.of(self._usage))
        return None

    def _read_compaction(self, data: Mapping[str, Any], document_id: str) -> ModelUse:
        """The request for a summary repeats the whole conversation, so its price depends on
        whether that was cached. The rows of the replies show if it is."""
        about = data.get("compact_metadata", {})
        before, after = about.get("pre_tokens") or 0, about.get("post_tokens") or 0
        is_cached = bool(Tokens.of(self._usage).cache_read or Tokens.of(self._usage).cache_write)
        tokens = (
            Tokens(output=after, cache_read=before)
            if is_cached
            else Tokens(input=before, output=after)
        )
        self._begin()
        return self._count(f"compaction-{data.get('uuid')}", document_id, tokens)

    def _read_total(self, result: ResultMessage, document_id: str) -> ModelUse | None:
        total = Decimal(str(result.total_cost_usd or 0)).quantize(Decimal("0.000001"))
        if total == self._usd or result.total_cost_usd is None:
            return None
        used = Tokens()
        for model in (result.model_usage or {}).values():
            used = used.plus(
                Tokens(
                    model.get("inputTokens", 0),
                    model.get("outputTokens", 0),
                    model.get("cacheCreationInputTokens", 0),
                    model.get("cacheReadInputTokens", 0),
                )
            )
        self._begin()
        rest = used.plus(self._counted, times=-1)
        return self._count(None, document_id, rest, usd=total - self._usd)

    def _count(
        self, message_id: str | None, document_id: str, tokens: Tokens, usd: Decimal | None = None
    ) -> ModelUse:
        usd = tokens.cost(self._model) if usd is None else usd
        self._counted = self._counted.plus(tokens)
        self._usd += usd
        return ModelUse(
            message_id=message_id,
            document_id=document_id,
            model=self._model,
            started_at=self._started_at,
            seconds=round(time.monotonic() - self._timer, 3),
            input_tokens=tokens.input,
            output_tokens=tokens.output,
            cache_write_tokens=tokens.cache_write,
            cache_read_tokens=tokens.cache_read,
            usd=usd,
        )
