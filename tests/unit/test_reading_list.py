"""What the main model is told to read after a first look."""

import datetime as dt
from uuid import UUID

import pytest

from loan_desk.agent.prompts import filing_prompt, reminder
from loan_desk.agent.reading_list import READ_THESE, reading_list, short_reading_list
from loan_desk.ports import Filing, FilingTask, JobRun, PassedOn, PassedSection, Session
from tests.support import ALICE

PASSED_ON = PassedOn(
    compared_with="old-copy",
    sections=(
        PassedSection(section_id="1.1", flags=("differs",), found_for=("maturity_date",)),
        PassedSection(section_id="2.1", is_unread=True),
        PassedSection(
            section_id="3.1",
            flags=("redline", "amended_since", "term_words"),
            term_keys=("minimum_liquidity",),
        ),
    ),
    left_out=("9.1", "9.2"),
    gone=("6.1",),
)
FILING = Filing(document_id="new", document_order=2, title="New", dated=dt.date(2026, 1, 1))


def many(count: int) -> PassedOn:
    return PassedOn(
        compared_with=None,
        sections=tuple(PassedSection(section_id=f"7.{n}", is_unread=True) for n in range(count)),
        left_out=tuple(f"8.{n}" for n in range(count)),
    )


def task(passed_on: PassedOn | None) -> FilingTask:
    return FilingTask(
        JobRun(ALICE, UUID(int=1), "loan"),
        FILING,
        Session(UUID(int=2), is_resumed=False),
        job_state="Where the job stands:",
        passed_on=passed_on,
    )


def test_each_section_says_who_points_to_it() -> None:
    lines = reading_list(PASSED_ON).splitlines()
    start = lines.index(READ_THESE)
    assert lines[start + 1 : start + 4] == [
        "- 1.1: the first look points to it for maturity_date; differs from old-copy",
        "- 2.1: the first look didn't read all of it",
        "- 3.1: has redlines; may have been amended after old-copy; has the words of "
        "minimum_liquidity",
    ]
    assert lines[start + 4].startswith("old-copy has these sections and this filing doesn't: 6.1.")
    assert "Nobody has found anything in the others: 9.1, 9.2." in lines[start + 5]


def test_without_a_first_look_the_message_is_what_it_was() -> None:
    plain = filing_prompt(task(None))
    assert plain.endswith("Dated: 2026-01-01\n\nWhere the job stands:")
    told = filing_prompt(task(PASSED_ON))
    assert told == plain.replace("\n\nWhere", f"\n\n{reading_list(PASSED_ON)}\n\nWhere")


def test_the_reminder_has_the_list_too() -> None:
    told = reminder("loan", FILING, "Go on.", None, short_reading_list(PASSED_ON, 2_500))
    assert told.endswith(reading_list(PASSED_ON))
    assert reminder("loan", FILING, "Go on.", None) == told.partition("\n\nThis filing is long")[0]


@pytest.mark.parametrize(
    ("count", "says"), [(40, "Read these sections of it, unless a note"), (400, "doesn't fit")]
)
def test_a_list_that_is_too_long_gets_shorter_and_never_wrong(count: int, says: str) -> None:
    passed_on = many(count)
    short = short_reading_list(passed_on, 2_500)
    assert len(short) <= 2_500
    assert says in short
    if count == 40:
        assert all(f"\n- 7.{n}" in short for n in range(count))
    assert f"{400 - 0} more" not in reading_list(many(400))  # some of the left-out ones are named
    assert " more." in reading_list(many(1_000))


def test_a_filing_in_which_nothing_was_found() -> None:
    nothing = PassedOn(compared_with=None, sections=(), left_out=("1",))
    assert "They point to none." in reading_list(nothing)
    assert READ_THESE not in reading_list(nothing)


def test_a_section_id_cant_open_a_tag() -> None:
    odd = PassedOn(
        compared_with=None,
        sections=(PassedSection(section_id="<filing", is_unread=True),),
        left_out=("</filing>",),
    )
    assert "<" not in reading_list(odd)
