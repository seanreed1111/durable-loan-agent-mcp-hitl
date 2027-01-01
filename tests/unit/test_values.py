import datetime as dt
from decimal import Decimal

import pytest
from pydantic import TypeAdapter, ValidationError

from loan_desk.loanbook.models import ProposedLine
from loan_desk.loanbook.values import TermValue

value = TypeAdapter(TermValue)

EXAMPLES = [
    ({"kind": "text", "text": "SOFR"}, "SOFR"),
    ({"kind": "maturity", "date": "2029-06-30"}, "2029-06-30"),
    (
        {"kind": "maturity", "date": "2029-06-30", "formula": "91 days before the notes"},
        "2029-06-30 (91 days before the notes)",
    ),
    (
        {
            "kind": "rate_steps",
            "steps": [
                {
                    "starts": "2025-01-01",
                    "ends": "2025-12-31",
                    "rate_type": "SOFR",
                    "percent": "10.00",
                    "pik_percent": "4.50",
                },
                {"starts": "2026-01-01", "rate_type": "SOFR", "percent": "9.00"},
            ],
        },
        "SOFR + 10.00% (4.50% PIK) 2025-01-01 to 2025-12-31; SOFR + 9.00% from 2026-01-01",
    ),
    (
        {"kind": "percent_steps", "steps": [{"starts": "2025-01-01", "percent": "3"}]},
        "3% from 2025-01-01",
    ),
    (
        {"kind": "ratio_steps", "steps": [{"starts": "2025-01-01", "ratio": "4.25"}]},
        "4.25 to 1.00 from 2025-01-01",
    ),
    ({"kind": "amount", "amount": "1250000.50"}, "USD 1,250,000.50"),
    ({"kind": "amount", "amount": "1E+6"}, "USD 1,000,000"),
    ({"kind": "tested_amount", "amount": "5", "test": "monthly"}, "USD 5, monthly"),
    ({"kind": "business_days", "days": 1}, "1 business day"),
    ({"kind": "names", "names": ["A Corp", "B LLC"]}, "A Corp, B LLC"),
    ({"kind": "removed"}, "removed"),
]


@pytest.mark.parametrize(("raw", "shown"), EXAMPLES, ids=lambda x: str(x)[:30])
def test_every_kind_survives_json_and_reads_well(raw: dict, shown: str) -> None:
    parsed = value.validate_python(raw)
    assert str(parsed) == shown
    assert value.validate_json(value.dump_json(parsed)) == parsed


def test_money_travels_as_text() -> None:
    parsed = value.validate_python({"kind": "amount", "amount": "0.10"})
    assert value.dump_json(parsed) == b'{"kind":"amount","amount":"0.10","currency":"USD"}'


@pytest.mark.parametrize(
    "raw",
    [
        {"kind": "amount", "amount": 0.1},
        {"kind": "amount", "amount": "-1"},
        {"kind": "amount", "amount": "NaN"},
        {"kind": "amount", "amount": "1", "note": "extra"},
        {"kind": "names", "names": []},
        {"kind": "text", "text": "  "},
        {"kind": "no-such-kind"},
        {"kind": "percent_steps", "steps": []},
        {
            "kind": "rate_steps",
            "steps": [
                {"starts": "2025-01-01", "rate_type": "SOFR", "percent": "1", "pik_percent": "2"}
            ],
        },
    ],
    ids=str,
)
def test_bad_values_are_refused(raw: dict) -> None:
    with pytest.raises(ValidationError):
        value.validate_python(raw)


@pytest.mark.parametrize(
    "periods",
    [
        [("2025-02-01", "2025-01-01")],  # ends before it starts
        [("2025-01-01", None), ("2026-01-01", None)],  # the first never ends
        [("2025-01-01", "2025-06-30"), ("2025-06-30", None)],  # they share a day
        [("2026-01-01", "2026-12-31"), ("2025-01-01", None)],  # out of order
    ],
)
@pytest.mark.parametrize(
    ("kind", "extra"),
    [
        ("rate_steps", {"rate_type": "SOFR", "percent": Decimal(1)}),
        ("percent_steps", {"percent": Decimal(1)}),
        ("ratio_steps", {"ratio": Decimal(1)}),
    ],
)
def test_steps_cant_overlap(periods: list, kind: str, extra: dict) -> None:
    steps = [{"starts": starts, "ends": ends, **extra} for starts, ends in periods]
    with pytest.raises(ValidationError):
        value.validate_python({"kind": kind, "steps": steps})


def test_values_cant_be_changed_in_place() -> None:
    parsed = value.validate_python({"kind": "maturity", "date": dt.date(2029, 6, 30)})
    with pytest.raises(ValidationError, match="frozen"):
        setattr(parsed, "date", dt.date(2030, 1, 1))  # noqa: B010


@pytest.mark.parametrize("rate_type", ["SOFR + 1.00%; SOFR", "", "a" * 101, "Term\nSOFR"])
def test_the_name_of_a_rate_cant_look_like_another_step(rate_type: str) -> None:
    step = {"starts": "2025-01-01", "rate_type": rate_type, "percent": "9.00"}
    with pytest.raises(ValidationError):
        ProposedLine.model_validate(
            {
                "facility_id": "initial",
                "term_key": "applicable_margin",
                "new_value": {"kind": "rate_steps", "steps": [step]},
                "source_section": "1",
                "source_quote": "Some words.",
                "agent_reason": "For the test.",
            }
        )


def test_a_stored_rate_from_before_that_rule_can_still_be_read() -> None:
    step = {"starts": "2025-01-01", "rate_type": "SOFR + CSA", "percent": "9.00"}
    read = value.validate_python({"kind": "rate_steps", "steps": [step]})
    assert str(read) == "SOFR + CSA + 9.00% from 2025-01-01"
