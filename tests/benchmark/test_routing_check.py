"""The check of model routing, with the real filings of the invented loan and two long copies."""

import asyncio
from collections.abc import Mapping
from pathlib import Path

import pytest

from benchmarks.databases import open_databases
from benchmarks.fictional_loan import Answer, read_answers, read_loan
from benchmarks.long_copies import (
    CONFORMED,
    NEW_PARTY_SECTION,
    RESTATED,
    answers_with_long_copies,
    read_loan_with_long_copies,
    script_with_long_copies,
)
from benchmarks.routing_check import Checked, differences, run_one
from loan_desk.agent.scripted import Script
from loan_desk.filings.load import read_filings
from loan_desk.filings.signals import flag
from loan_desk.jobs.first_look import estimate_tokens
from loan_desk.loan_file import LoanFile
from loan_desk.ports import FilingFlags, Section

pytestmark = pytest.mark.benchmark


def _flags(loan: LoanFile) -> Mapping[str, FilingFlags]:
    found: dict[str, FilingFlags] = {}
    earlier: list[tuple[str, list[Section]]] = []
    for name, filing in zip([f.document_id for f in loan.filings], read_filings(loan), strict=True):
        sections = [
            Section(
                section_id=section.section_id,
                heading=section.heading,
                blocks=tuple(block.runs for block in section.blocks),
            )
            for section in filing.sections
        ]
        found[name] = flag(sections, earlier, loan.terms)
        earlier.append((name, sections))
    return found


def test_only_the_two_copies_are_long(tmp_path: Path) -> None:
    found = _flags(read_loan_with_long_copies(tmp_path))
    is_long = [name for name, flags in found.items() if estimate_tokens(flags.length) >= 8_000]
    assert is_long == [CONFORMED, RESTATED]
    # There is nothing to compare the first copy's other sections with, so a first look at it
    # couldn't leave anything out. The second one is compared with the first.
    assert all(section.flags for section in found[CONFORMED].sections)
    left = [section.section_id for section in found[RESTATED].sections if not section.flags]
    assert len(left) == 32
    assert NEW_PARTY_SECTION not in left


def test_the_dataset_and_its_answers_stay_as_they_are(tmp_path: Path) -> None:
    before, after = read_loan(), read_loan_with_long_copies(tmp_path)
    assert after.filings[:13] == before.filings
    assert after.loan.loan_id != before.loan.loan_id
    answers = answers_with_long_copies()
    assert {n: answers[n] for n in list(answers)[:13]} == read_answers(before)


async def test_a_job_ends_the_same_with_routing_on_and_off(tmp_path: Path) -> None:
    """And also if the cheaper model overlooks every change, since the program flags all of them."""
    loan = read_loan_with_long_copies(tmp_path)
    script, answers = script_with_long_copies(), answers_with_long_copies()
    changed = {line.source_section for line in script.filings[-1].lines}
    async with open_databases() as databases:

        async def run(name: str, *, is_on: bool, overlooks: tuple[str, ...] = ()) -> Checked:
            return await run_one(
                databases,
                loan,
                script,
                answers,
                tmp_path / name,
                uses_model_routing=is_on,
                overlooks=overlooks,
            )

        off, on, overlooking = await asyncio.gather(
            run("off", is_on=False),
            run("on", is_on=True),
            run("overlooking", is_on=True, overlooks=tuple(changed)),
        )
    for checked in (off, on, overlooking):
        assert checked.problems == []
        assert differences(off.change_sets, checked.change_sets) == []
    assert list(off.requests) == ["claude-opus-5-5"]
    assert list(on.requests) == ["claude-haiku-5-5", "claude-opus-5-5"]
    _check_usage(on, script, answers)
    (look,) = [taken.look for taken in overlooking.usage.routes if taken.look]
    assert look.passages == ()


def _check_usage(on: Checked, script: Script, answers: Mapping[str, Answer]) -> None:
    steps = [
        (taken.document_id, taken.route.step, taken.route.model)
        for taken in on.usage.routes
        if taken.route
    ]
    names = [filing.document_id for filing in script.filings]
    assert steps == [
        *((name, "filing", "claude-opus-5-5") for name in names[:-1]),
        (RESTATED, "first_look", "claude-haiku-5-5"),
        (RESTATED, "filing", "claude-opus-5-5"),
    ]
    used = sum(each.replies for taken in on.usage.routes for each in taken.used)
    assert used == sum(on.requests.values())
    caught = on.usage.caught
    assert caught.changes == sum(len(answer.changes) for answer in answers.values()) == 29
    assert caught.flagged_changes == 29
    assert (caught.facilities, caught.flagged_facilities) == (1, 0)
