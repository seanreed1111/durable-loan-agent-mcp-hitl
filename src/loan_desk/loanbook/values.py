"""What a loan term can hold: one frozen model per kind, told apart by ``kind``.

``term_definitions.value_kind`` names the kind each term takes. Any term can also be
``removed``. Money and percentages are ``Decimal`` and travel as strings, never as floats.
``str(value)`` is how a value is shown to the approver.
"""

import datetime as dt
import itertools
from collections.abc import Sequence
from decimal import Decimal
from typing import Annotated, Literal, Protocol, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator


def _refuse_floats(value: object) -> object:
    if isinstance(value, float):
        raise ValueError("write numbers with a decimal part as text, such as '6.50'")
    return value


Number = Annotated[Decimal, BeforeValidator(_refuse_floats), Field(ge=0)]
Text = Annotated[str, Field(min_length=1, max_length=1000)]
# Such as "Term SOFR". Without the characters with which one step could be made to look like two.
RateType = Annotated[str, Field(pattern=r"^[^;%+\n]{1,100}$")]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)


class _Period(Protocol):
    @property
    def starts(self) -> dt.date: ...
    @property
    def ends(self) -> dt.date | None: ...


def _check_periods(steps: Sequence[_Period]) -> None:
    for step in steps:
        if step.ends is not None and step.ends < step.starts:
            raise ValueError(f"a step ends on {step.ends}, before it starts on {step.starts}")
    for earlier, later in itertools.pairwise(steps):
        if earlier.ends is None or later.starts <= earlier.ends:
            raise ValueError(f"the step from {later.starts} overlaps the one before it")


def _show_period(step: _Period) -> str:
    return f"{step.starts} to {step.ends}" if step.ends else f"from {step.starts}"


class TextValue(_Frozen):
    kind: Literal["text"] = "text"
    text: Text

    def __str__(self) -> str:
        return self.text


class MaturityValue(_Frozen):
    """A fixed date, or a formula with the date it works out to."""

    kind: Literal["maturity"] = "maturity"
    date: dt.date
    formula: Text | None = None

    def __str__(self) -> str:
        return f"{self.date} ({self.formula})" if self.formula else str(self.date)


class RateStep(_Frozen):
    """``pik_percent`` is the part of the margin added to the debt instead of paid in cash."""

    starts: dt.date
    ends: dt.date | None = None  # the last day, or open-ended
    rate_type: RateType
    percent: Number
    pik_percent: Number = Decimal(0)

    @model_validator(mode="after")
    def _pik_is_part_of_the_margin(self) -> Self:
        if self.pik_percent > self.percent:
            raise ValueError("the PIK part can't be more than the whole margin")
        return self


class RateStepsValue(_Frozen):
    kind: Literal["rate_steps"] = "rate_steps"
    steps: tuple[RateStep, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _periods_are_in_order(self) -> Self:
        _check_periods(self.steps)
        return self

    def __str__(self) -> str:
        return "; ".join(
            f"{s.rate_type} + {s.percent}%"
            + (f" ({s.pik_percent}% PIK)" if s.pik_percent else "")
            + f" {_show_period(s)}"
            for s in self.steps
        )


class PercentStep(_Frozen):
    starts: dt.date
    ends: dt.date | None = None
    percent: Number


class PercentStepsValue(_Frozen):
    kind: Literal["percent_steps"] = "percent_steps"
    steps: tuple[PercentStep, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _periods_are_in_order(self) -> Self:
        _check_periods(self.steps)
        return self

    def __str__(self) -> str:
        return "; ".join(f"{s.percent}% {_show_period(s)}" for s in self.steps)


class RatioStep(_Frozen):
    starts: dt.date
    ends: dt.date | None = None
    ratio: Number


class RatioStepsValue(_Frozen):
    kind: Literal["ratio_steps"] = "ratio_steps"
    steps: tuple[RatioStep, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _periods_are_in_order(self) -> Self:
        _check_periods(self.steps)
        return self

    def __str__(self) -> str:
        return "; ".join(f"{s.ratio} to 1.00 {_show_period(s)}" for s in self.steps)


class AmountValue(_Frozen):
    kind: Literal["amount"] = "amount"
    amount: Number
    currency: str = Field(default="USD", pattern="^[A-Z]{3}$")

    def __str__(self) -> str:
        return f"{self.currency} {self.amount:,f}"


class AmountWithTestValue(_Frozen):
    """An amount, and how and when the borrower is tested against it."""

    kind: Literal["tested_amount"] = "tested_amount"
    amount: Number
    currency: str = Field(default="USD", pattern="^[A-Z]{3}$")
    test: Text

    def __str__(self) -> str:
        return f"{self.currency} {self.amount:,f}, {self.test}"


class BusinessDaysValue(_Frozen):
    kind: Literal["business_days"] = "business_days"
    days: int = Field(ge=0)

    def __str__(self) -> str:
        return f"{self.days} business day{'' if self.days == 1 else 's'}"


class NamesValue(_Frozen):
    kind: Literal["names"] = "names"
    names: tuple[Text, ...] = Field(min_length=1)

    def __str__(self) -> str:
        return ", ".join(self.names)


class RemovedValue(_Frozen):
    """The filing deletes the term."""

    kind: Literal["removed"] = "removed"

    def __str__(self) -> str:
        return "removed"


TermValue = Annotated[
    TextValue
    | MaturityValue
    | RateStepsValue
    | PercentStepsValue
    | RatioStepsValue
    | AmountValue
    | AmountWithTestValue
    | BusinessDaysValue
    | NamesValue
    | RemovedValue,
    Field(discriminator="kind"),
]
ValueKind = Literal[
    "text",
    "maturity",
    "rate_steps",
    "percent_steps",
    "ratio_steps",
    "amount",
    "tested_amount",
    "business_days",
    "names",
]
