"""What the agent may propose, and what happens when it says it twice."""

import datetime as dt
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from loan_desk.loanbook.models import (
    ChangeSet,
    LineDecision,
    ProposedFacility,
    ProposedLine,
    RefusalCode,
    Refused,
)
from loan_desk.loanbook.values import (
    AmountValue,
    AmountWithTestValue,
    MaturityValue,
    RateStep,
    RateStepsValue,
    RemovedValue,
)
from tests.integration.conftest import Desk, decision_on
from tests.support import ALICE, BOB, DANA, LOAN

pytestmark = pytest.mark.integration

FIRST_MATURITY = ProposedLine(
    facility_id="initial",
    term_key="maturity_date",
    new_value=MaturityValue(date=dt.date(2027, 1, 16)),
    effective_from=dt.date(2024, 1, 16),
    source_section="1.1",
    source_quote='"Maturity Date" means, for the Initial Term Loan, January 16, 2027.',
    agent_reason="The agreement sets it.",
)
INCREMENTAL = ProposedFacility(
    facility_id="incremental", name="Incremental Term Loan", source_quote="Incremental Term Loan"
)


def reject_all(change_set: ChangeSet) -> list[LineDecision]:
    return [
        LineDecision(change_id=line.change_id, is_approved=False, reject_reason="No.")
        for line in change_set.lines
    ]


async def propose(desk: Desk, *lines: ProposedLine, filing: str = "credit-agreement"):
    return await desk.loan_book.propose_changes(ALICE, desk.job_id, LOAN, filing, lines)


async def test_repeating_a_proposal_adds_no_row(desk: Desk) -> None:
    first = await propose(desk, FIRST_MATURITY)
    events = await desk.count("audit.events")
    assert await propose(desk, FIRST_MATURITY) == first
    assert await desk.count("loanbook.change_sets") == 1
    assert await desk.count("loanbook.proposed_changes") == 1
    assert await desk.count("audit.events") == events


async def test_another_value_for_the_same_term_replaces_the_draft_line(desk: Desk) -> None:
    first = await propose(desk, FIRST_MATURITY)
    value = MaturityValue(date=dt.date(2027, 1, 16), formula="three years after closing")
    second = await propose(desk, FIRST_MATURITY.model_copy(update={"new_value": value}))
    assert [line.new_value for line in second.lines] == [value]
    assert [line.change_id for line in second.lines] == [line.change_id for line in first.lines]


async def test_a_submitted_proposal_is_frozen(desk: Desk) -> None:
    await propose(desk, FIRST_MATURITY)
    submitted = await desk.loan_book.submit_change_set(ALICE, desk.job_id, LOAN, "credit-agreement")
    assert submitted.status == "pending"
    assert submitted.payload_sha256
    again = await desk.loan_book.submit_change_set(ALICE, desk.job_id, LOAN, "credit-agreement")
    assert again == submitted
    assert await propose(desk, FIRST_MATURITY) == submitted
    with pytest.raises(Refused, match="can't change any more"):
        await propose(desk, FIRST_MATURITY.model_copy(update={"agent_reason": "Another one."}))


async def test_the_agent_works_ahead_on_lines_that_are_still_pending(desk: Desk) -> None:
    agreement, first, second = await desk.run_agent()
    assert first.lines[0].base_change_id == agreement.lines[0].change_id
    assert second.lines[0].base_change_id == first.lines[0].change_id
    assert second.lines[0].old_value == first.lines[0].new_value
    assert second.lines[0].old_value_status == "pending"
    assert agreement.lines[0].old_value_status == "none"
    assert await desk.count("loanbook.term_versions") == 0


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"source_quote": '"Maturity Date" means January 16, 2030.'}, "quote_not_found"),
        ({"source_section": "9.9"}, "quote_not_found"),
        ({"source_section": "6.1"}, "quote_not_found"),  # a real quote, in the wrong section
        ({"facility_id": "all"}, "wrong_facility"),
        ({"facility_id": "no-such-one"}, "unknown_facility"),
        ({"term_key": "minimum_liquidity"}, "wrong_kind"),
        ({"term_key": "no_such_term"}, "not_found"),
        ({"new_value": AmountValue(amount=5)}, "wrong_kind"),
        ({"new_value": RemovedValue()}, "nothing_to_remove"),
    ],
)
async def test_a_bad_line_is_refused_and_nothing_is_saved(
    desk: Desk, change: dict, code: RefusalCode
) -> None:
    bad = FIRST_MATURITY.model_copy(update=change)
    with pytest.raises(Refused) as refused:
        await propose(desk, bad)
    assert refused.value.code == code
    assert await desk.count("loanbook.change_sets") == 0
    (event,) = await desk.rows("SELECT * FROM audit.events WHERE outcome = 'refused'")
    assert event["subject_ids"]["refusal"] == code
    assert event["actor_name"] == "Alice"
    assert "change_set_id" not in event["subject_ids"]  # it was never saved


async def test_a_whole_loan_term_cant_name_a_facility(desk: Desk) -> None:
    line = ProposedLine(
        facility_id="initial",
        term_key="minimum_liquidity",
        new_value=AmountWithTestValue(amount=5_000_000, test="quarterly"),
        effective_from=dt.date(2024, 1, 16),
        source_section="6.1",
        source_quote="less than $5,000,000",
        agent_reason="The agreement sets it.",
    )
    with pytest.raises(Refused, match="uses 'all'"):
        await propose(desk, line)


async def test_a_new_facility_can_come_from_an_earlier_filing_of_the_job_only(desk: Desk) -> None:
    maturity = ProposedLine(
        facility_id="incremental",
        term_key="maturity_date",
        new_value=MaturityValue(date=dt.date(2028, 1, 16)),
        effective_from=dt.date(2026, 6, 1),
        source_section="1",
        source_quote="June 30, 2029",
        agent_reason="For the test.",
    )
    with pytest.raises(Refused) as refused:
        await propose(desk, maturity, filing="amendment-2")
    assert refused.value.code == "unknown_facility"

    agreement_facility = INCREMENTAL.model_copy(update={"source_quote": "Initial Term Loan"})
    await desk.loan_book.propose_changes(
        ALICE, desk.job_id, LOAN, "credit-agreement", [FIRST_MATURITY], [agreement_facility]
    )
    with pytest.raises(Refused):  # a draft can still change
        await propose(desk, maturity, filing="amendment-2")
    await desk.loan_book.submit_change_set(ALICE, desk.job_id, LOAN, "credit-agreement")
    with pytest.raises(Refused):  # another job doesn't see it
        await desk.loan_book.propose_changes(ALICE, uuid4(), LOAN, "amendment-2", [maturity])
    saved = await propose(desk, maturity, filing="amendment-2")
    assert saved.lines[0].facility_name == "Incremental Term Loan"


async def test_a_new_facility_needs_a_quote_and_a_free_id(desk: Desk) -> None:
    for facility, code in (
        (INCREMENTAL.model_copy(update={"source_quote": "Delayed Draw"}), "quote_not_found"),
        (INCREMENTAL.model_copy(update={"facility_id": "initial"}), "wrong_facility"),
    ):
        with pytest.raises(Refused) as refused:
            await desk.loan_book.propose_changes(
                ALICE, desk.job_id, LOAN, "amendment-2", [FIRST_MATURITY], [facility]
            )
        assert refused.value.code == code


async def test_a_change_cant_start_before_the_value_it_replaces(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    await desk.decide(agreement)
    line = ProposedLine(
        facility_id="initial",
        term_key="maturity_date",
        new_value=MaturityValue(date=dt.date(2028, 1, 16)),
        effective_from=dt.date(2024, 1, 16),  # the day the current value starts
        source_section="1",
        source_quote="January 16, 2028",
        agent_reason="For the test.",
    )
    with pytest.raises(Refused) as refused:
        await desk.loan_book.propose_changes(ALICE, uuid4(), LOAN, "amendment-1", [line])
    assert refused.value.code == "out_of_order"


async def test_another_job_cant_propose_what_is_already_written(desk: Desk) -> None:
    agreement, first, _ = await desk.run_agent()
    await desk.decide(agreement)
    with pytest.raises(Refused) as refused:
        await desk.loan_book.propose_changes(
            ALICE, uuid4(), LOAN, "credit-agreement", [FIRST_MATURITY]
        )
    assert refused.value.code == "already_settled"
    await desk.decide(first)
    with pytest.raises(Refused) as refused:
        await desk.loan_book.submit_change_set(
            ALICE, uuid4(), LOAN, "amendment-1", has_no_changes=True
        )
    assert refused.value.code == "already_settled"


async def test_a_job_cant_propose_again_what_was_written_from_the_same_filing(desk: Desk) -> None:
    """One line of it was rejected, so the filing is open. That is no way back to the others."""
    agreement, *_ = await desk.run_agent()
    yes, no = agreement.lines[:2], agreement.lines[2]
    await desk.decide(
        agreement,
        *(LineDecision(change_id=line.change_id, is_approved=True) for line in yes),
        LineDecision(change_id=no.change_id, is_approved=False, reject_reason="No."),
    )
    for job_id in (desk.job_id, uuid4()):
        with pytest.raises(Refused) as refused:
            await desk.loan_book.propose_changes(
                ALICE, job_id, LOAN, "credit-agreement", [FIRST_MATURITY]
            )
        assert refused.value.code == "already_written"


async def test_a_filing_can_be_recorded_as_changing_nothing(desk: Desk) -> None:
    args = (ALICE, desk.job_id, LOAN, "amendment-1")
    with pytest.raises(Refused, match="Nothing was proposed"):
        await desk.loan_book.submit_change_set(*args)
    recorded = await desk.loan_book.submit_change_set(*args, has_no_changes=True)
    assert (recorded.status, recorded.lines) == ("no_changes", ())
    assert await desk.loan_book.submit_change_set(*args, has_no_changes=True) == recorded
    with pytest.raises(Refused, match="changing nothing"):
        await desk.loan_book.submit_change_set(*args)

    await propose(desk, FIRST_MATURITY)
    with pytest.raises(Refused, match="already proposed changes"):
        await desk.loan_book.submit_change_set(
            ALICE, desk.job_id, LOAN, "credit-agreement", has_no_changes=True
        )
    with pytest.raises(Refused, match="at least one"):
        await propose(desk)


async def test_nobody_reaches_a_draft_by_knowing_the_job_id(desk: Desk) -> None:
    mine = await propose(desk, FIRST_MATURITY)
    theirs = await desk.loan_book.propose_changes(
        BOB, desk.job_id, LOAN, "credit-agreement", [FIRST_MATURITY]
    )
    assert theirs.change_set_id != mine.change_set_id
    assert theirs.proposed_by_name == "Bob"


async def test_one_persons_lines_never_build_on_anothers(desk: Desk) -> None:
    await desk.run_agent()
    facility = await desk.rows("SELECT * FROM loanbook.proposed_facilities")
    assert len(facility) == 1  # Alice's job proposed a new facility
    line = FIRST_MATURITY.model_copy(
        update={
            "effective_from": dt.date(2026, 6, 1),
            "source_section": "2",
            "source_quote": "December 31, 2028",
        }
    )
    args = (BOB, desk.job_id, LOAN, "amendment-2")
    mine = await desk.loan_book.propose_changes(*args, [line])
    assert mine.lines[0].old_value_status == "none"
    with pytest.raises(Refused) as refused:
        await desk.loan_book.propose_changes(
            *args, [line.model_copy(update={"facility_id": "incremental"})]
        )
    assert refused.value.code == "unknown_facility"


async def test_a_line_builds_on_the_newest_earlier_value_when_it_is_submitted(desk: Desk) -> None:
    agreement, first, _ = await desk.run_agent()
    await desk.decide(agreement)
    line = FIRST_MATURITY.model_copy(
        update={
            "new_value": MaturityValue(date=dt.date(2029, 6, 30)),
            "effective_from": dt.date(2026, 6, 1),
            "source_section": "1",
            "source_quote": "June 30, 2029",
        }
    )
    job_id = uuid4()
    draft = await desk.loan_book.propose_changes(ALICE, job_id, LOAN, "amendment-2", [line])
    assert str(draft.lines[0].old_value) == "2027-01-16"
    await desk.decide(first)
    submitted = await desk.loan_book.submit_change_set(ALICE, job_id, LOAN, "amendment-2")
    assert str(submitted.lines[0].old_value) == "2028-01-16"
    assert submitted.lines[0].old_value_status == "written"


async def test_a_line_never_builds_on_a_rejected_one(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    await desk.loan_book.decide_change_set(DANA, decision_on(agreement, *reject_all(agreement)))
    line = FIRST_MATURITY.model_copy(
        update={"source_section": "1", "source_quote": "January 16, 2028"}
    )
    # A new job, so that the filing can be proposed again. Its id is the only thing that differs.
    saved = await desk.loan_book.propose_changes(ALICE, uuid4(), LOAN, "amendment-1", [line])
    assert saved.lines[0].old_value_status == "none"


async def test_a_removed_term_leaves_the_record_and_cant_be_removed_twice(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    await desk.decide(agreement)
    job_id = uuid4()
    line = FIRST_MATURITY.model_copy(
        update={
            "new_value": RemovedValue(),
            "effective_from": dt.date(2025, 3, 14),
            "source_section": "1",
            "source_quote": "January 16, 2028",
        }
    )
    await desk.loan_book.propose_changes(ALICE, job_id, LOAN, "amendment-1", [line])
    removal = await desk.loan_book.submit_change_set(ALICE, job_id, LOAN, "amendment-1")
    await desk.decide(removal)
    terms = await desk.loan_book.get_terms(LOAN, dt.date(2026, 12, 28))
    assert "maturity_date" not in {term.term_key for term in terms}
    again = line.model_copy(
        update={"effective_from": dt.date(2026, 6, 1), "source_quote": "June 30, 2029"}
    )
    with pytest.raises(Refused) as refused:
        await desk.loan_book.propose_changes(ALICE, job_id, LOAN, "amendment-2", [again])
    assert refused.value.code == "nothing_to_remove"


async def test_an_unknown_loan_or_filing_is_refused(desk: Desk) -> None:
    for loan_id, filing in ((LOAN, "amendment-9"), ("other-loan", "credit-agreement")):
        with pytest.raises(Refused) as refused:
            await desk.loan_book.propose_changes(
                ALICE, desk.job_id, loan_id, filing, [FIRST_MATURITY]
            )
        assert refused.value.code == "not_found"


# --- Taking a proposal back -------------------------------------------------------------


async def withdraw(desk: Desk, filing: str = "credit-agreement") -> ChangeSet:
    return await desk.loan_book.withdraw_change_set(ALICE, desk.job_id, LOAN, filing)


async def test_a_withdrawn_proposal_makes_room_for_a_new_one(desk: Desk) -> None:
    await propose(desk, FIRST_MATURITY)
    first = await desk.loan_book.submit_change_set(ALICE, desk.job_id, LOAN, "credit-agreement")
    withdrawn = await withdraw(desk)
    assert withdrawn.change_set_id == first.change_set_id
    assert {withdrawn.status, *(line.status for line in withdrawn.lines)} == {"withdrawn"}
    events = await desk.count("audit.events")
    assert await withdraw(desk) == withdrawn  # safe to repeat
    assert await desk.count("audit.events") == events
    with pytest.raises(Refused, match="not pending"):
        await desk.decide(first)

    second = await propose(desk, FIRST_MATURITY)
    assert (second.revision, second.status) == (first.revision + 1, "draft")
    assert (await withdraw(desk)).change_set_id == second.change_set_id  # a draft can go too


async def test_a_proposal_that_others_build_on_is_withdrawn_last(desk: Desk) -> None:
    """Otherwise the later ones would wait for a person with values that can't be written."""
    before = await desk.run_agent()
    for filing, latest in (("credit-agreement", "amendment-2"), ("amendment-1", "amendment-2")):
        with pytest.raises(Refused, match=f"Withdraw {latest} first") as refused:
            await withdraw(desk, filing)
        assert refused.value.code == "is_built_on"
    assert await desk.loan_book.get_change_sets(LOAN) == before

    for filing in ("amendment-2", "amendment-1", "credit-agreement"):
        assert (await withdraw(desk, filing)).status == "withdrawn"
    again = await desk.run_agent()
    assert [change_set.revision for change_set in again] == [2, 2, 2]
    for change_set in again:
        dates = [
            LineDecision(
                change_id=line.change_id,
                is_approved=True,
                effective_from=dt.date(2026, 8, 15) if line.is_conditional else None,
            )
            for line in change_set.lines
        ]
        result = await desk.decide(change_set, *dates)
        assert {line.status for line in result.lines} == {"applied"}


async def test_only_an_undecided_proposal_can_be_withdrawn(desk: Desk) -> None:
    with pytest.raises(Refused, match="Nothing was proposed"):
        await withdraw(desk)
    agreement, *_ = await desk.run_agent()
    await desk.decide(agreement)
    with pytest.raises(Refused) as refused:
        await withdraw(desk)
    assert refused.value.code == "not_pending"
    assert await desk.count("loanbook.term_versions") == 3

    other_job = uuid4()
    await desk.loan_book.submit_change_set(
        ALICE, other_job, LOAN, "amendment-1", has_no_changes=True
    )
    with pytest.raises(Refused, match="no_changes, so it can't be withdrawn"):
        await desk.loan_book.withdraw_change_set(ALICE, other_job, LOAN, "amendment-1")


def incremental_maturity(filing_section: str, quote: str) -> ProposedLine:
    return ProposedLine(
        facility_id="incremental",
        term_key="maturity_date",
        new_value=MaturityValue(date=dt.date(2028, 12, 31)),
        effective_from=dt.date(2026, 6, 1),
        source_section=filing_section,
        source_quote=quote,
        agent_reason="For the test.",
    )


async def _facility_in_the_agreement(desk: Desk, job_id: UUID, name: str) -> None:
    facility = ProposedFacility(
        facility_id="incremental", name=name, source_quote="Initial Term Loan"
    )
    await desk.loan_book.propose_changes(
        ALICE, job_id, LOAN, "credit-agreement", [FIRST_MATURITY], [facility]
    )
    await desk.loan_book.submit_change_set(ALICE, job_id, LOAN, "credit-agreement")


LATER = incremental_maturity("2", "for the Incremental Term Loan, December 31, 2028.")


async def test_a_facility_cant_be_withdrawn_from_under_a_later_line(desk: Desk) -> None:
    await _facility_in_the_agreement(desk, desk.job_id, "First Name")
    await propose(desk, LATER, filing="amendment-2")
    with pytest.raises(Refused, match="Withdraw amendment-2 first"):
        await withdraw(desk)
    await withdraw(desk, "amendment-2")
    await withdraw(desk)
    with pytest.raises(Refused) as refused:  # nothing new can use it
        await propose(desk, LATER, filing="amendment-2")
    assert refused.value.code == "unknown_facility"


async def test_the_facility_name_that_was_shown_is_the_one_that_is_written(desk: Desk) -> None:
    """Another job got the same facility id into the loan book first, under another name."""
    await _facility_in_the_agreement(desk, desk.job_id, "First Name")
    await propose(desk, LATER, filing="amendment-2")
    later = await desk.loan_book.submit_change_set(ALICE, desk.job_id, LOAN, "amendment-2")
    assert (later.lines[0].facility_name, later.lines[0].old_value_status) == ("First Name", "none")

    other_job = uuid4()
    await _facility_in_the_agreement(desk, other_job, "Other Name")
    section_six = "The Borrower will not permit Liquidity"
    margin = RateStep(starts=dt.date(2026, 6, 1), rate_type="SOFR", percent=Decimal(6))
    another_term = incremental_maturity("6.1", section_six).model_copy(
        update={"term_key": "applicable_margin", "new_value": RateStepsValue(steps=(margin,))}
    )
    third_job = uuid4()
    facility = ProposedFacility(
        facility_id="incremental", name="Other Name", source_quote="Initial Term Loan"
    )
    await desk.loan_book.propose_changes(
        ALICE, third_job, LOAN, "credit-agreement", [another_term], [facility]
    )
    await desk.decide(
        await desk.loan_book.submit_change_set(ALICE, third_job, LOAN, "credit-agreement")
    )

    (shown,) = [
        s
        for s in await desk.loan_book.get_change_sets(LOAN)
        if s.change_set_id == later.change_set_id
    ]
    assert shown.lines[0].facility_name == "First Name"
    assert shown.lines[0].old_value_status == "out_of_date"
    assert shown.lines[0].status == "stale"


async def test_one_proposal_shows_one_name_for_a_new_facility(desk: Desk) -> None:
    """The facility is proposed again, under another name, after a line that already uses it."""
    await _facility_in_the_agreement(desk, desk.job_id, "First Name")
    await propose(desk, LATER, filing="amendment-2")
    margin = RateStep(starts=dt.date(2026, 6, 1), rate_type="SOFR", percent=Decimal(6))
    another_line = LATER.model_copy(
        update={"term_key": "applicable_margin", "new_value": RateStepsValue(steps=(margin,))}
    )
    again = ProposedFacility(
        facility_id="incremental", name="Second Name", source_quote="Incremental Term Loan"
    )
    await desk.loan_book.propose_changes(
        ALICE, desk.job_id, LOAN, "amendment-2", [another_line], [again]
    )
    later = await desk.loan_book.submit_change_set(ALICE, desk.job_id, LOAN, "amendment-2")
    assert [line.facility_name for line in later.lines] == ["Second Name", "Second Name"]
    await desk.settle("credit-agreement")
    await desk.settle("amendment-1")
    await desk.decide(later)
    (facility,) = await desk.rows(
        "SELECT name FROM loanbook.facilities WHERE facility_id = 'incremental'"
    )
    assert facility["name"] == "Second Name"


async def test_nothing_is_removed_twice(desk: Desk) -> None:
    """The value was there when the line was drafted, and is gone when it is submitted."""
    agreement, *_ = await desk.run_agent()
    await desk.decide(agreement)
    remove = FIRST_MATURITY.model_copy(
        update={
            "new_value": RemovedValue(),
            "effective_from": dt.date(2025, 3, 14),
            "source_section": "1",
            "source_quote": "January 16, 2028.",
        }
    )
    early, late = uuid4(), uuid4()
    await desk.loan_book.propose_changes(ALICE, early, LOAN, "amendment-1", [remove])
    remove_later = remove.model_copy(
        update={"effective_from": dt.date(2026, 7, 1), "source_quote": "June 30, 2029."}
    )
    await desk.loan_book.propose_changes(ALICE, late, LOAN, "amendment-2", [remove_later])
    await desk.decide(await desk.loan_book.submit_change_set(ALICE, early, LOAN, "amendment-1"))
    submitted = await desk.loan_book.submit_change_set(ALICE, late, LOAN, "amendment-2")
    assert (submitted.status, submitted.lines) == ("no_changes", ())


async def test_a_new_facility_cant_have_the_name_of_another(desk: Desk) -> None:
    """The id is different, and a person goes by the name."""
    _, _, second = await desk.run_agent()
    (known,) = second.facilities
    line = ProposedLine.model_validate(
        second.lines[1].model_dump(include=set(ProposedLine.model_fields))
    ).model_copy(update={"facility_id": "incremental-2"})
    assert line.facility_id != known.facility_id
    await desk.loan_book.withdraw_change_set(ALICE, desk.job_id, LOAN, "amendment-2")
    for name in ("initial  term\u200b loan", "Initial Term Loan"):
        new = known.model_copy(update={"facility_id": "incremental-2", "name": name})
        with pytest.raises(Refused, match="Facility initial has that name already") as refused:
            await desk.loan_book.propose_changes(
                ALICE, desk.job_id, LOAN, "amendment-2", [line], [new]
            )
        assert refused.value.code == "wrong_facility"
    await desk.loan_book.propose_changes(
        ALICE,
        desk.job_id,
        LOAN,
        "amendment-2",
        [line],
        [known.model_copy(update={"facility_id": "incremental-2"})],
    )


async def test_a_facility_that_was_rejected_doesnt_keep_its_name(desk: Desk) -> None:
    """Bob rejects it because of its id, and the agent sends it again with the right one."""
    *_, second = await desk.run_agent()
    await desk.settle("credit-agreement")
    await desk.settle("amendment-1")
    (new,) = second.facilities
    no = [
        LineDecision(change_id=x.change_id, is_approved=False, reject_reason="Wrong id.")
        for x in second.lines
    ]
    await desk.decide(second, *no)
    line = next(x for x in second.lines if x.facility_id == new.facility_id)
    better = ProposedLine.model_validate(
        line.model_dump(include=set(ProposedLine.model_fields)) | {"facility_id": "right-id"}
    )
    names = (ALICE, desk.job_id, LOAN, "amendment-2")
    renamed = new.model_copy(update={"facility_id": "right-id"})
    await desk.loan_book.propose_changes(*names, [better], [renamed])
    submitted = await desk.loan_book.submit_change_set(*names)
    assert [x.facility_id for x in submitted.lines] == ["right-id"]
