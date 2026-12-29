import datetime as dt

import pytest

from loan_desk.clock import SystemClock, show_time
from loan_desk.demo import _field, demo_job_id, printable, typed_actor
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
        ("  Zoë\n  O'Neil ", "Zoë O'Neil"),
    ],
)
def test_text_from_a_filing_cant_control_the_terminal(raw: str, shown: str) -> None:
    assert printable(raw) == shown
    assert _field("Quote", raw) == f"    {'Quote':<14}{shown}"


def test_the_same_name_in_another_case_is_the_same_person() -> None:
    assert typed_actor("DANA").subject == typed_actor("Dana").subject
    assert typed_actor("Dana").subject != typed_actor("Alice").subject


def test_each_loan_has_one_demo_job() -> None:
    assert demo_job_id("a") == demo_job_id("a") != demo_job_id("b")
