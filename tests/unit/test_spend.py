import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from claude_agent_sdk import ResultMessage, SystemMessage
from claude_agent_sdk.types import StreamEvent

from loan_desk.agent.options import MODEL
from loan_desk.agent.runner import _is_about_money
from loan_desk.agent.usage import PRICES, Tokens, UsageMeter
from loan_desk.clock import SystemClock
from loan_desk.jobs.spend import period_start


def _day(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text).replace(tzinfo=dt.UTC)


@pytest.mark.parametrize(
    ("now", "start_day", "start"),
    [
        ("2026-12-29T12:00", 1, "2026-12-01"),
        ("2026-12-01T00:00", 1, "2026-12-01"),
        ("2026-12-14T23:59", 15, "2026-11-15"),
        ("2027-01-14T00:00", 15, "2026-12-15"),
        ("2027-02-28T00:00", 31, "2027-02-28"),  # the last day, in a month without a 31st
        ("2027-02-27T23:59", 31, "2027-01-31"),
        ("2027-03-30T00:00", 31, "2027-02-28"),
    ],
)
def test_a_credit_period_starts_on_the_same_day_each_month(
    now: str, start_day: int, start: str
) -> None:
    assert period_start(_day(now), start_day) == _day(start)


def test_the_period_goes_by_utc() -> None:
    new_york = dt.timezone(dt.timedelta(hours=-5))
    assert period_start(dt.datetime(2026, 12, 31, 20, tzinfo=new_york), 1) == _day("2027-01-01")


def test_the_model_that_the_agent_runs_on_has_a_price() -> None:
    assert MODEL in PRICES
    million = Tokens(1_000_000, 1_000_000, 1_000_000, 1_000_000)
    assert million.cost(MODEL) == Decimal("29.20")
    assert million.cost(f"{MODEL}-20261001") == million.cost(MODEL)
    assert million.cost("something-new") >= million.cost(MODEL)


def _event(**event: Any) -> StreamEvent:
    return StreamEvent(uuid="u", session_id="s", event=event)


def _reply(meter: UsageMeter, message_id: str, usage: dict, delta: dict) -> Any:
    message = {"id": message_id, "model": MODEL, "usage": usage}
    assert meter.read(_event(type="message_start", message=message), "a1") is None
    assert meter.read(_event(type="message_delta", usage=delta), "a1") is None
    return meter.read(_event(type="message_stop"), "a1")


def _compaction(before: int, after: int) -> SystemMessage:
    metadata = {"pre_tokens": before, "post_tokens": after}
    return SystemMessage("compact_boundary", {"uuid": "c", "compact_metadata": metadata})


def _result(total: float | None = None, **changes: Any) -> ResultMessage:
    values: dict[str, Any] = {"subtype": "success", "is_error": False, "num_turns": 1, **changes}
    return ResultMessage(
        duration_ms=1,
        duration_api_ms=1,
        session_id="s",
        total_cost_usd=total,
        **values,
    )


def test_the_output_tokens_come_from_the_end_of_the_reply() -> None:
    usage = {"input_tokens": 100, "output_tokens": 1, "cache_read_input_tokens": 1000}
    delta = {"output_tokens": 50, "cache_read_input_tokens": None}
    use = _reply(UsageMeter(MODEL, SystemClock()), "msg_1", usage, delta)
    assert (use.input_tokens, use.output_tokens, use.cache_read_tokens) == (100, 50, 1000)
    assert use.usd == Decimal("0.0016")
    assert (use.message_id, use.document_id) == ("msg_1", "a1")


def test_a_compaction_is_counted_as_cached_if_the_replies_were() -> None:
    cached, plain = (UsageMeter(MODEL, SystemClock()) for _ in range(2))
    _reply(cached, "msg_1", {"cache_creation_input_tokens": 60_000}, {"output_tokens": 9})
    _reply(plain, "msg_1", {"input_tokens": 60_000}, {"output_tokens": 9})
    one, other = (
        cached.read(_compaction(69_000, 7_000), "a1"),
        plain.read(_compaction(69_000, 7_000), "a1"),
    )
    assert one is not None and other is not None
    assert (one.cache_read_tokens, one.input_tokens) == (69_000, 0)
    assert (other.cache_read_tokens, other.input_tokens) == (0, 69_000)
    assert one.usd < other.usd


def test_what_the_replies_dont_show_gets_a_row_of_its_own() -> None:
    meter = UsageMeter(MODEL, SystemClock())
    _reply(meter, "msg_1", {"input_tokens": 1000}, {"output_tokens": 0})  # $0.004
    assert meter.read(_result(None), "a1") is None  # an error before the first reply
    used = {MODEL: {"inputTokens": 1500, "outputTokens": 0}}
    rest = meter.read(_result(0.006, model_usage=used), "a1")
    assert rest is not None
    assert (rest.message_id, rest.input_tokens, rest.usd) == (None, 500, Decimal("0.002"))
    assert meter.read(_result(0.006, model_usage=used), "a1") is None  # the total goes on


@pytest.mark.parametrize(
    ("status", "changes", "is_about_money"),
    [
        (400, {"terminal_reason": "api_error"}, True),
        (402, {}, True),
        (429, {}, True),
        (400, {"terminal_reason": "prompt_too_long"}, False),
        (401, {}, False),
        (500, {}, False),
        (None, {"subtype": "error_max_turns"}, False),
        (None, {"subtype": "error_max_budget_usd"}, True),
    ],
)
def test_which_errors_wait_for_a_person(status: int | None, changes: dict, is_about_money: bool):
    result = _result(is_error=True, api_error_status=status, **changes)
    assert _is_about_money(result) is is_about_money
