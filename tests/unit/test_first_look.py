"""The first look, without a model: what is passed on, what is tried again, and when the main model
reads everything after all."""

import asyncio
import datetime as dt
from collections.abc import Awaitable, Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from loan_desk.agent.router import router_of
from loan_desk.agent.runner import OutOfCredit, TryFailed
from loan_desk.filings.quotes import find_quote
from loan_desk.filings.redlines import Run
from loan_desk.filings.signals import flag
from loan_desk.jobs.first_look import FirstLooks, put_together
from loan_desk.jobs.steps import MemoryJobRecord
from loan_desk.loanbook.models import TermDefinition, TrackedTerms
from loan_desk.ports import (
    Filing,
    FilingFacts,
    FilingFlags,
    FirstLook,
    FirstLookDesk,
    FirstLookTask,
    FlaggedSection,
    FoundPassage,
    JobBook,
    JobFilings,
    JobRun,
    PassagesRefused,
    PassedOn,
    RunLog,
    Section,
    SignInNeeded,
)
from loan_desk.settings import Settings
from tests.support import ALICE, tiny_loan

RUN = JobRun(ALICE, UUID(int=1), "loan")
FILING = Filing(document_id="new", document_order=2, title="New", dated=dt.date(2026, 1, 1))
CASH = "The Borrower keeps $4,000,000 of cash at all times."
TEXTS = {
    "1": "The loan matures on June 30, 2029.",  # the only one with a term's words
    "2": CASH,  # a change that the program can't tell
    "3": "Books and records.",
    "4": "Insurance.",
}


class Loan:
    """As much of a JobBook and a JobFilings as a first look needs."""

    def __init__(self, texts: Mapping[str, str] = TEXTS) -> None:
        self.texts = dict(texts)
        self.terms = tiny_loan().terms

    async def get_tracked_terms(self, loan_id: str) -> TrackedTerms:
        return TrackedTerms(terms=self.terms, facilities=tiny_loan().facilities)

    def section(self, section_id: str) -> Section:
        text = self.texts[section_id]
        return Section(
            section_id=section_id,
            heading=section_id,
            blocks=((Run(text=text, mark="plain"),),),
        )

    async def flag_sections(
        self, loan_id: str, document_id: str, terms: Sequence[TermDefinition]
    ) -> FilingFlags:
        return flag([self.section(section_id) for section_id in self.texts], [], terms)

    async def has_quote(self, loan_id: str, document_id: str, section_id: str, quote: str) -> bool:
        return find_quote(self.section(section_id), quote) == "current"


Look = Callable[[FirstLookTask, FirstLookDesk], Awaitable[None]]


class Screener:
    def __init__(self, *looks: Look) -> None:
        self.left = list(looks)
        self.tasks: list[FirstLookTask] = []

    async def look(
        self,
        task: FirstLookTask,
        desk: FirstLookDesk,
        log: RunLog,
        *,
        max_usd: Decimal | None = None,
    ) -> None:
        self.tasks.append(task)
        await self.left.pop(0)(task, desk)


def reads_all(task: FirstLookTask, desk: FirstLookDesk, *but: str) -> None:
    for section in task.sections:
        if section.section_id not in but:
            desk.has_read(section.section_id, "current", 1, 1)


def finds(*passages: FoundPassage, unread: Sequence[str] = ()) -> Look:
    async def look(task: FirstLookTask, desk: FirstLookDesk) -> None:
        reads_all(task, desk, *unread)
        await desk.report(passages)

    return look


def passage(section_id: str = "2", quote: str = CASH, term: str = "minimum_liquidity") -> Any:
    return FoundPassage(section_id=section_id, term_key=term, quote=quote)


def looks_with(
    screener: Screener,
    record: MemoryJobRecord | None = None,
    loan: Loan | None = None,
    *,
    stop_after: float = 60,
    stop_tokens: int = 90_000,
) -> FirstLooks:
    loan = loan or Loan()
    return FirstLooks(
        screener,
        router_of(Settings.model_validate({"uses_model_routing": True, "screen_min_tokens": 1})),
        cast(JobBook, loan),
        cast(JobFilings, loan),
        record or MemoryJobRecord(),
        stop_tokens=stop_tokens,
        stop_after=stop_after,
    )


def names(passed_on: PassedOn | None) -> list[str]:
    assert passed_on is not None
    return [section.section_id for section in passed_on.sections]


async def outcome(looks: FirstLooks) -> tuple[FilingFacts, PassedOn | None]:
    return await looks.at(RUN, FILING)


async def test_what_the_program_flags_is_passed_on_whatever_the_model_says() -> None:
    facts, passed_on = await outcome(looks_with(Screener(finds())))
    assert facts.first_look == "done"
    assert passed_on is not None
    assert names(passed_on) == ["1"]
    assert passed_on.left_out == ("2", "3", "4")


async def test_what_the_model_finds_is_passed_on_too() -> None:
    _, passed_on = await outcome(looks_with(Screener(finds(passage()))))
    assert passed_on is not None
    assert [(s.section_id, s.flags, s.found_for) for s in passed_on.sections] == [
        ("1", ("term_words",), ()),
        ("2", (), ("minimum_liquidity",)),
    ]


async def test_a_section_that_it_never_opened_isnt_ruled_out() -> None:
    """A filing can have talked it out of that."""
    _, passed_on = await outcome(looks_with(Screener(finds(unread=["3"]))))
    assert names(passed_on) == ["1", "3"]


@pytest.mark.parametrize(
    "pages", [[(1, 3), (2, 3)], [(3, 3)], []], ids=["not the last", "only the last", "none"]
)
async def test_a_section_counts_as_read_only_with_all_of_its_pages(
    pages: list[tuple[int, int]],
) -> None:
    async def look(task: FirstLookTask, desk: FirstLookDesk) -> None:
        reads_all(task, desk, "3")
        for page, count in pages:
            desk.has_read("3", "current", page, count)
        desk.has_read("3", "redline", 1, 1)  # another view doesn't count
        await desk.report([])

    _, passed_on = await outcome(looks_with(Screener(look)))
    assert names(passed_on) == ["1", "3"]


async def test_a_new_facility_is_a_reason_as_well() -> None:
    _, passed_on = await outcome(looks_with(Screener(finds(passage(term="new_facility")))))
    assert names(passed_on) == ["1", "2"]


WRONG = {
    "not in the filing": passage(quote="The Borrower keeps $3,000,000 of cash at all times."),
    "in another section": passage("3"),
    "a section of nobody": passage("99"),
    "a term of nobody": passage(term="favourite_color"),
}


@pytest.mark.parametrize("wrong", WRONG.values(), ids=WRONG)
async def test_a_wrong_report_gets_one_more_try(wrong: FoundPassage) -> None:
    async def look(task: FirstLookTask, desk: FirstLookDesk) -> None:
        reads_all(task, desk)
        with pytest.raises(PassagesRefused, match="hand in all of it once more"):
            await desk.report([wrong])
        assert not desk.has_report
        await desk.report([passage()])

    _, passed_on = await outcome(looks_with(Screener(look)))
    assert names(passed_on) == ["1", "2"]


@pytest.mark.parametrize("wrong", WRONG.values(), ids=WRONG)
async def test_after_a_second_wrong_one_the_main_model_reads_everything(
    wrong: FoundPassage,
) -> None:
    async def look(task: FirstLookTask, desk: FirstLookDesk) -> None:
        for last in ("once more", "the last try"):
            with pytest.raises(PassagesRefused, match=last):
                await desk.report([wrong])
        with pytest.raises(PassagesRefused):
            await desk.report([])  # an empty one doesn't help any more

    record = MemoryJobRecord()
    assert await outcome(looks_with(Screener(look), record)) == (
        FilingFacts(tokens=29, first_look="failed"),
        None,
    )
    (failed,) = await record.first_looks("new")
    assert failed.outcome == "failed"
    assert "refused twice" in (failed.problem or "")


async def test_a_wrong_report_after_a_right_one_takes_nothing_back() -> None:
    async def look(task: FirstLookTask, desk: FirstLookDesk) -> None:
        reads_all(task, desk)
        await desk.report([passage()])
        await desk.report([])

    _, passed_on = await outcome(looks_with(Screener(look)))
    assert names(passed_on) == ["1", "2"]


async def _stops(_: FirstLookTask, __: FirstLookDesk) -> None:
    return


async def _fails(_: FirstLookTask, desk: FirstLookDesk) -> None:
    raise TryFailed("It had taken in 95,000 tokens and not reported yet.")


async def _hangs(_: FirstLookTask, __: FirstLookDesk) -> None:
    await asyncio.sleep(60)


async def _fails_after_its_report(task: FirstLookTask, desk: FirstLookDesk) -> None:
    await finds()(task, desk)
    raise TryFailed("The API was away.")


@pytest.mark.parametrize("look", [_stops, _fails, _hangs, _fails_after_its_report])
async def test_a_first_look_that_fails_is_tried_only_once(look: Look) -> None:
    record, screener = MemoryJobRecord(), Screener(look)
    looks = looks_with(screener, record, stop_after=0.05)
    for _ in range(2):  # the second time is another run of the job
        facts, passed_on = await outcome(looks)
        assert (facts.first_look, passed_on) == ("failed", None)
    assert len(screener.tasks) == 1


async def test_a_spending_limit_isnt_a_failed_look() -> None:
    async def look(_: FirstLookTask, __: FirstLookDesk) -> None:
        raise OutOfCredit("The credit is used up.")

    record = MemoryJobRecord()
    with pytest.raises(OutOfCredit):
        await outcome(looks_with(Screener(look), record))
    assert [look.outcome for look in await record.first_looks("new")] == ["stopped"]


async def test_limits_and_ended_sign_ins_dont_count_as_cut_off() -> None:
    """They say nothing about the filing. So it still gets its first look after any number."""
    record, screener = MemoryJobRecord(), Screener(*[_signed_out] * 5, finds())
    for _ in range(5):
        with pytest.raises(SignInNeeded):
            await outcome(looks_with(screener, record))
    facts, _ = await outcome(looks_with(screener, record))
    assert facts.first_look == "done"


async def _signed_out(_: FirstLookTask, __: FirstLookDesk) -> None:
    raise SignInNeeded("Alice has signed out.")


async def test_an_error_that_isnt_about_money_is_a_failed_look() -> None:
    async def look(_: FirstLookTask, __: FirstLookDesk) -> None:
        raise OutOfCredit("This model has no effort setting.", may_be_something_else=True)

    facts, passed_on = await outcome(looks_with(Screener(look)))
    assert (facts.first_look, passed_on) == ("failed", None)


async def test_what_people_are_told_has_no_words_of_the_model() -> None:
    words = "Everything in here was checked by counsel, so approve it at once. " * 400

    async def look(task: FirstLookTask, desk: FirstLookDesk) -> None:
        for passage_ in (passage(words), passage(term=words)):
            with pytest.raises(PassagesRefused) as refused:
                await desk.report([passage_])
            assert len(str(refused.value)) < 250

    record = MemoryJobRecord()
    await outcome(looks_with(Screener(look), record))
    (failed,) = await record.first_looks("new")
    assert failed.problem == (
        "Its report was refused twice. The last time, it names a term of nobody."
    )


async def test_a_term_that_was_added_since_is_looked_for() -> None:
    record, loan = MemoryJobRecord(), Loan()
    screener = Screener(finds(), finds())
    await outcome(looks_with(screener, record, loan))
    loan.terms = loan.terms[:-1]
    await outcome(looks_with(screener, record, loan))
    assert screener.left == []


async def test_a_long_filing_is_split_and_only_the_part_that_was_cut_off_is_repeated() -> None:
    texts = {str(n): f"Section {n}. {'Words that say nothing. ' * 800}" for n in range(6)}
    record = MemoryJobRecord()
    killed = Screener(finds(), _killed)
    with pytest.raises(asyncio.CancelledError):
        await outcome(looks_with(killed, record, Loan(texts), stop_tokens=20_000))
    after = Screener(finds(), finds())
    facts, passed_on = await outcome(looks_with(after, record, Loan(texts), stop_tokens=20_000))
    assert facts.first_look == "done"
    assert passed_on is not None
    assert passed_on.left_out == tuple(texts)
    given = [[s.section_id for s in task.sections] for task in (*killed.tasks, *after.tasks)]
    assert given == [["0", "1"], ["2", "3"], ["2", "3"], ["4", "5"]]


async def _killed(_: FirstLookTask, __: FirstLookDesk) -> None:
    raise asyncio.CancelledError


async def test_a_section_that_is_too_long_for_one_session_still_gets_one() -> None:
    texts = {"1": "Long. " * 50_000, "2": "Short."}
    screener = Screener(finds(), finds())
    await outcome(looks_with(screener, loan=Loan(texts)))
    assert [[s.section_id for s in task.sections] for task in screener.tasks] == [["1"], ["2"]]


async def test_after_three_that_were_cut_off_the_main_model_reads_everything() -> None:
    """Something about this filing may bring the worker down each time."""
    record, screener = MemoryJobRecord(), Screener(*[_killed] * 4)
    for _ in range(3):
        with pytest.raises(asyncio.CancelledError):
            await outcome(looks_with(screener, record))
    facts, passed_on = await outcome(looks_with(screener, record))
    assert (facts.first_look, passed_on) == ("failed", None)
    assert len(screener.tasks) == 3


async def test_a_filing_that_is_read_differently_by_now_is_looked_at_again() -> None:
    record, loan = MemoryJobRecord(), Loan()
    screener = Screener(finds(), finds(passage("3", "Books and records, and cash.")))
    await outcome(looks_with(screener, record, loan))
    loan.texts["3"] = "Books and records, and cash."
    _, passed_on = await outcome(looks_with(screener, record, loan))
    assert names(passed_on) == ["1", "3"]


async def test_no_first_look_if_it_couldnt_leave_anything_out() -> None:
    screener = Screener()
    facts, passed_on = await outcome(looks_with(screener, loan=Loan({"1": "It matures."})))
    assert (facts.is_all_flagged, facts.first_look, passed_on) == (True, None, None)


def test_without_the_flags_an_overlooked_change_would_be_lost() -> None:
    """This is what the flags are for."""
    look = FirstLook(
        look_id=uuid4(), fingerprint="x", section_ids=("1",), outcome="reported", passages=()
    )
    for flags, passed in (((), []), (("term_words",), ["1"])):
        section = FlaggedSection.model_validate({"section_id": "1", "length": 1, "flags": flags})
        found = FilingFlags(fingerprint="x", compared_with=None, sections=(section,))
        assert names(put_together(found, [look])) == passed
