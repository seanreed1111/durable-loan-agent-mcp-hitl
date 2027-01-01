import datetime as dt
from uuid import UUID

import pytest

from loan_desk.clock import SystemClock, show_time
from loan_desk.demo import _ask_about, _field, demo_job_id, printable
from loan_desk.loanbook.models import ChangeLine
from loan_desk.loanbook.values import MaturityValue, RemovedValue
from loan_desk.printable import looks_of
from tests.contracts import check_clock


def test_system_clock() -> None:
    check_clock(SystemClock())


@pytest.mark.parametrize(
    ("utc", "shown"),
    [
        ((2026, 12, 28, 3, 5), "2026-12-27 10:05 PM EST"),
        ((2026, 12, 28, 17, 0), "2026-12-28 12:00 PM EST"),
        ((2026, 7, 1, 4, 30), "2026-07-01 12:30 AM EST"),
    ],
)
def test_times_are_shown_in_us_eastern(utc: tuple[int, ...], shown: str) -> None:
    assert show_time(dt.datetime(*utc, tzinfo=dt.UTC)) == shown


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("\x1b[2J\x1b[1;1HApproved", "[2J[1;1HApproved"),  # clears the screen
        ("June 30\rJuly 31", "June 30 July 31"),  # writes over the line
        ("a\u202eb\u200bc", "abc"),  # reversed and invisible text
        ("5\u3164,\u2800000\ufe0f\u034f", "5,000"),  # these show nothing, and aren't spaces
        ("  Zoë\n  O'Neil ", "Zoë O'Neil"),
    ],
)
def test_text_from_a_filing_cant_control_the_terminal(raw: str, shown: str) -> None:
    assert printable(raw) == shown
    assert _field("Quote", raw) == f"    {'Quote':<14}{shown}"


def test_names_that_look_the_same_count_as_the_same() -> None:
    name = "Incremental Term Loan"
    for other in (
        "incremental  term loan",
        "Incremental\u200b Term Loan",
        "\uff29ncremental Term Loan",
    ):
        assert looks_of(other) == looks_of(name)
    assert looks_of("Second Incremental Term Loan") != looks_of(name)


@pytest.mark.parametrize("is_deleted", [True, False])
def test_the_approver_is_told_when_a_quote_is_deleted_text(is_deleted: bool) -> None:
    line = ChangeLine(
        change_id=UUID(int=1),
        facility_id="initial",
        facility_name="Initial Term Loan",
        term_key="maturity_date",
        term_label="Maturity date",
        new_facility_quote=None,
        old_value=MaturityValue(date=dt.date(2028, 1, 16)),
        old_value_status="written",
        new_value=RemovedValue(),
        effective_from=dt.date(2026, 6, 1),
        decided_effective_from=None,
        base_term_version_id=1,
        base_change_id=None,
        source_section="1",
        source_quote="the fifth anniversary",
        quotes_deleted_text=is_deleted,
        agent_reason="Struck out.",
        status="pending",
        reject_reason=None,
    )
    shown: list[str] = []
    _ask_about(line, lambda _: "a", shown.append)
    assert ("This is deleted text" in "\n".join(shown)) is is_deleted


def test_each_loan_has_one_demo_job() -> None:
    assert demo_job_id("a") == demo_job_id("a") != demo_job_id("b")
