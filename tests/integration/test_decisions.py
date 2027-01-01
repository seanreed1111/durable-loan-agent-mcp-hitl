"""Approving is the write. These are the rules around it."""

import asyncio
import datetime as dt
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError

from loan_desk.clock import SystemClock
from loan_desk.loanbook.models import (
    ChangeSet,
    LineDecision,
    ProposedLine,
    RefusalCode,
    Refused,
)
from loan_desk.loanbook.service import PostgresLoanBook, payload_sha256
from loan_desk.loanbook.values import MaturityValue
from tests.integration.conftest import Desk, decision_on
from tests.support import ALICE, BOB, DANA, LOAN, FixedClock

pytestmark = pytest.mark.integration

MET = dt.date(2026, 8, 15)
VERSIONS = """
    SELECT facility_id, term_key, value, lower(valid) AS starts, upper(valid) AS ends,
           approved_by_name
    FROM loanbook.term_versions WHERE term_key = :term_key ORDER BY facility_id, valid
"""


def approve(change_set: ChangeSet, line: int, date: dt.date | None = None) -> LineDecision:
    change_id = change_set.lines[line].change_id
    return LineDecision(change_id=change_id, is_approved=True, effective_from=date)


def reject(change_set: ChangeSet, line: int, reason: str = "Wrong date.") -> LineDecision:
    change_id = change_set.lines[line].change_id
    return LineDecision(change_id=change_id, is_approved=False, reject_reason=reason)


async def test_approving_writes_one_version_and_closes_the_old_one(desk: Desk) -> None:
    agreement, first, _ = await desk.run_agent()
    await desk.decide(agreement)
    result = await desk.decide(first)
    assert [line.status for line in result.lines] == ["applied", "applied"]
    old, new = await desk.rows(VERSIONS, term_key="maturity_date")
    assert (old["value"]["date"], old["ends"]) == ("2027-01-16", dt.date(2025, 3, 14))
    assert (new["value"]["date"], new["starts"], new["ends"]) == (
        "2028-01-16",
        dt.date(2025, 3, 14),
        None,
    )
    assert new["approved_by_name"] == "Dana"


async def test_the_change_behind_a_version_is_about_the_same_term(desk: Desk) -> None:
    for change_set in (await desk.run_agent())[:2]:
        await desk.decide(change_set)
    mismatches = await desk.rows(
        """
        SELECT * FROM loanbook.term_versions v
        JOIN loanbook.proposed_changes c USING (change_id)
        JOIN loanbook.change_sets s USING (change_set_id)
        WHERE (v.loan_id, v.facility_id, v.term_key, v.value)
          IS DISTINCT FROM (s.loan_id, c.facility_id, c.term_key, c.new_value)
        """
    )
    assert mismatches == []


async def test_rejecting_writes_no_term(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    result = await desk.decide(agreement, *(reject(agreement, n) for n in range(3)))
    assert {line.status for line in result.lines} == {"rejected"}
    assert await desk.count("loanbook.term_versions") == 0
    changes = await desk.rows("SELECT reject_reason FROM loanbook.proposed_changes")
    assert [c["reject_reason"] for c in changes].count("Wrong date.") == 3


async def test_repeating_a_decision_returns_the_first_result(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    first = await desk.decide(agreement)
    events = await desk.count("audit.events")
    everything = decision_on(agreement)
    backwards = everything.model_copy(update={"lines": everything.lines[::-1]})
    assert await desk.loan_book.decide_change_set(DANA, backwards) == first
    assert await desk.count("loanbook.term_versions") == 3
    assert await desk.count("audit.events") == events


async def test_a_decided_proposal_cant_be_decided_differently(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    await desk.decide(agreement)
    changed_mind = decision_on(agreement, *(reject(agreement, n) for n in range(3)))
    for actor, decision in ((DANA, changed_mind), (BOB, decision_on(agreement))):
        with pytest.raises(Refused, match="Dana already decided") as refused:
            await desk.loan_book.decide_change_set(actor, decision)
        assert refused.value.code == "already_decided"


async def test_when_two_people_decide_at_once_one_wins(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    results = await asyncio.gather(
        *(desk.loan_book.decide_change_set(who, decision_on(agreement)) for who in (DANA, BOB)),
        return_exceptions=True,
    )
    (loser,) = [r for r in results if isinstance(r, BaseException)]
    assert isinstance(loser, Refused)
    assert loser.code == "already_decided"
    assert await desk.count("loanbook.term_versions") == 3


async def test_the_approver_has_to_have_seen_this_proposal(desk: Desk) -> None:
    agreement, first, _ = await desk.run_agent()
    decision = decision_on(agreement).model_copy(update={"payload_sha256": first.payload_sha256})
    with pytest.raises(Refused) as refused:
        await desk.loan_book.decide_change_set(DANA, decision)
    assert refused.value.code == "payload_changed"


async def test_you_cant_approve_your_own_proposal_unless_it_is_allowed(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    with pytest.raises(Refused) as refused:
        await desk.loan_book.decide_change_set(ALICE, decision_on(agreement))
    assert refused.value.code == "self_approval"
    assert await desk.count("loanbook.term_versions") == 0
    (event,) = await desk.rows("SELECT * FROM audit.events WHERE outcome = 'refused'")
    assert event["job_id"] == desk.job_id

    relaxed = PostgresLoanBook(desk.app, desk.filings, SystemClock(), allows_self_approval=True)
    result = await relaxed.decide_change_set(ALICE, decision_on(agreement))
    assert result.decided_by_name == "Alice"


async def test_a_proposal_from_before_sign_in_can_only_be_rejected(desk: Desk) -> None:
    """Whoever typed the name Dana may be the Dana who has signed in now."""
    agreement, *_ = await desk.run_agent()
    async with desk.owner.begin() as conn:
        await conn.exec_driver_sql(
            "UPDATE loanbook.change_sets SET proposed_by = 'typed:dana', proposed_by_name = 'Dana'"
        )
    with pytest.raises(Refused, match="Dana only typed that name") as refused:
        await desk.loan_book.decide_change_set(DANA, decision_on(agreement))
    assert refused.value.code == "self_approval"
    assert await desk.count("loanbook.term_versions") == 0

    lines = tuple(
        LineDecision(change_id=line.change_id, is_approved=False, reject_reason="Too old.")
        for line in agreement.lines
    )
    rejection = decision_on(agreement).model_copy(update={"lines": lines})
    result = await desk.loan_book.decide_change_set(DANA, rejection)
    assert {line.status for line in result.lines} == {"rejected"}


async def test_every_line_needs_a_complete_answer(desk: Desk) -> None:
    agreement, first, second = await desk.run_agent()
    await desk.decide(agreement)
    await desk.decide(first)
    written = await desk.count("loanbook.term_versions")
    good = [approve(second, 0), approve(second, 1), approve(second, 2, MET)]
    nobody = uuid4()
    for bad in (
        good[:2],  # one line missing
        [*good, good[0]],  # one line twice
        [*good, LineDecision(change_id=nobody, is_approved=True)],  # a line that isn't there
        [*good[:2], approve(second, 2)],  # conditional, but no date
        [approve(second, 0, MET), *good[1:]],  # a date nobody asked for
        [reject(second, 0, "  "), *good[1:]],  # no reason
        [good[0].model_copy(update={"reject_reason": "but"}), *good[1:]],  # both at once
    ):
        with pytest.raises(Refused) as refused:
            await desk.decide(second, *bad)
        assert refused.value.code == "decision_incomplete"
    assert await desk.count("loanbook.term_versions") == written


async def test_a_conditional_change_starts_on_the_date_the_approver_gives(desk: Desk) -> None:
    agreement, first, second = await desk.run_agent()
    await desk.decide(agreement)
    await desk.decide(first)
    await desk.decide(second, approve(second, 0), approve(second, 1), approve(second, 2, MET))
    old, new = await desk.rows(VERSIONS, term_key="minimum_liquidity")
    assert (old["ends"], new["starts"]) == (MET, MET)
    before = await desk.loan_book.get_terms(LOAN, MET - dt.timedelta(days=1))
    after = await desk.loan_book.get_terms(LOAN, MET)
    amounts = [str(t.value) for terms in (before, after) for t in terms if t.facility_id == "all"]
    assert [a.split(",")[0] for a in amounts] == ["USD 50", "USD 3"]


async def test_a_date_that_is_too_early_is_refused_and_nothing_is_written(desk: Desk) -> None:
    agreement, first, second = await desk.run_agent()
    await desk.decide(agreement)
    await desk.decide(first)
    written = await desk.count("loanbook.term_versions")
    too_early = approve(second, 2, dt.date(2024, 1, 16))
    with pytest.raises(Refused, match="Nothing was written") as refused:
        await desk.decide(second, approve(second, 0), approve(second, 1), too_early)
    assert refused.value.code == "out_of_order"
    assert await desk.count("loanbook.term_versions") == written
    (still,) = await desk.loan_book.get_change_sets(LOAN, status="pending")
    assert still.change_set_id == second.change_set_id


async def test_the_database_itself_refuses_overlapping_dates(desk: Desk) -> None:
    agreement, first, _ = await desk.run_agent()
    await desk.decide(agreement)
    async with desk.app.connect() as conn:
        with pytest.raises(IntegrityError, match="term_versions_loan_id_facility_id"):
            await conn.execute(
                text(
                    """
                    INSERT INTO loanbook.term_versions
                      (loan_id, facility_id, term_key, value, valid, change_id,
                       approved_by, approved_by_name, approved_at)
                    VALUES ('tiny-loan', 'initial', 'maturity_date', '{}', '[2025-01-01,)',
                            :change_id, 'x', 'x', now())
                    """
                ),
                {"change_id": first.lines[0].change_id},
            )


async def test_a_stale_line_doesnt_block_the_others(desk: Desk) -> None:
    """A line is usually marked before anybody decides on it. This one wasn't, as with a proposal
    from before the update that brought this."""
    agreement, first, second = await desk.run_agent()
    await desk.decide(agreement)
    await desk.decide(first, reject(first, 0), approve(first, 1))
    async with desk.owner.begin() as conn:
        await conn.exec_driver_sql(
            "UPDATE loanbook.proposed_changes SET status = 'pending' WHERE status = 'stale'"
        )
        await conn.exec_driver_sql("UPDATE loanbook.change_sets SET redo_status = 'none'")
    # Amendment 2 moves the maturity date that was just rejected. Its other lines are fine.
    (shown,) = await desk.loan_book.get_change_sets(LOAN, status="pending")
    assert shown.lines[0].old_value_status == "out_of_date"
    result = await desk.decide(
        second, approve(second, 0), approve(second, 1), approve(second, 2, MET)
    )
    assert [line.status for line in result.lines] == ["stale", "applied", "applied"]
    assert [line.term_version_id is None for line in result.lines] == [True, False, False]
    assert result.filings_to_redo == ("amendment-2",)
    (maturity,) = [
        t
        for t in await desk.loan_book.get_terms(LOAN, dt.date(2026, 12, 28))
        if (t.facility_id, t.term_key) == ("initial", "maturity_date")
    ]
    assert str(maturity.value) == "2027-01-16"


async def _from_another_job(desk: Desk, filing: str, starts: dt.date) -> ChangeSet:
    """A proposal to move the maturity date, from a job that hasn't seen the first one's."""
    job_id = uuid4()
    line = ProposedLine(
        facility_id="initial",
        term_key="maturity_date",
        new_value=MaturityValue(date=dt.date(2031, 1, 1)),
        effective_from=starts,
        source_section="1",
        source_quote="for the Initial Term Loan",
        agent_reason="For the test.",
    )
    await desk.loan_book.propose_changes(ALICE, job_id, LOAN, filing, [line])
    return await desk.loan_book.submit_change_set(ALICE, job_id, LOAN, filing)


@pytest.mark.parametrize("has_first_value", [False, True])
async def test_a_line_is_stale_once_another_job_has_changed_the_term(
    desk: Desk, has_first_value: bool
) -> None:
    agreement, first, _ = await desk.run_agent()
    if has_first_value:
        await desk.decide(agreement)
    # It starts later than everything else, so only what it builds on can stop it.
    other = await _from_another_job(desk, "amendment-2", dt.date(2027, 1, 1))
    assert other.lines[0].old_value_status == ("written" if has_first_value else "none")
    await desk.decide(first if has_first_value else agreement)

    shown = [s for s in await desk.loan_book.get_change_sets(LOAN) if s.job_id == other.job_id]
    assert shown[0].lines[0].old_value_status == "out_of_date"
    assert [line.status for line in shown[0].lines] == ["stale"]
    with pytest.raises(Refused) as refused:
        await desk.decide(other)
    assert refused.value.code == "needs_redo"


async def test_the_hash_covers_the_value_the_quote_and_the_date(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    line = agreement.lines[0]
    for change in (
        {"new_value": MaturityValue(date=dt.date(2099, 1, 1))},
        {"source_quote": "Something else entirely"},
        {"effective_from": dt.date(2024, 1, 17)},
    ):
        other = agreement.model_copy(update={"lines": (line.model_copy(update=change),)})
        same = agreement.model_copy(update={"lines": (line,)})
        assert payload_sha256(other) != payload_sha256(same)
    assert payload_sha256(agreement) == agreement.payload_sha256


async def test_a_term_records_when_it_was_approved(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    moment = dt.datetime(2026, 12, 28, 3, 0, tzinfo=dt.UTC)
    loan_book = PostgresLoanBook(desk.app, desk.filings, FixedClock(moment))
    result = await loan_book.decide_change_set(DANA, decision_on(agreement))
    assert result.decided_at == moment
    terms = await loan_book.get_terms(LOAN, dt.date(2026, 12, 28))
    assert {term.approved_at for term in terms} == {moment}


async def test_a_proposal_with_a_stale_line_has_to_be_redone(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    async with desk.owner.begin() as conn:  # phase 8 marks lines stale before a decision
        await conn.execute(
            text("UPDATE loanbook.proposed_changes SET status = 'stale' WHERE change_id = :id"),
            {"id": agreement.lines[0].change_id},
        )
    with pytest.raises(Refused) as refused:
        await desk.decide(agreement)
    assert refused.value.code == "needs_redo"


async def test_the_approver_is_told_when_a_line_adds_a_facility(desk: Desk) -> None:
    agreement, first, second = await desk.run_agent()
    assert [line.new_facility_quote is not None for line in second.lines] == [False, True, False]
    assert "further term loan" in str(second.lines[1].new_facility_quote)
    for change_set in (agreement, first):
        await desk.decide(change_set)
    await desk.decide(second, approve(second, 0), approve(second, 1), approve(second, 2, MET))
    decided = (await desk.loan_book.get_change_sets(LOAN))[2]
    assert decided.lines[1].new_facility_quote is None  # it exists now


async def test_a_new_facility_is_written_with_its_first_approved_line(desk: Desk) -> None:
    agreement, first, second = await desk.run_agent()
    await desk.decide(agreement)
    await desk.decide(first)
    facilities = "SELECT facility_id FROM loanbook.facilities ORDER BY facility_id"
    assert [f["facility_id"] for f in await desk.rows(facilities)] == ["all", "initial"]
    await desk.decide(second, reject(second, 0), approve(second, 1), reject(second, 2))
    assert [f["facility_id"] for f in await desk.rows(facilities)] == [
        "all",
        "incremental",
        "initial",
    ]


async def test_only_a_pending_proposal_can_be_decided(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    empty = await desk.loan_book.submit_change_set(
        ALICE, uuid4(), LOAN, "amendment-1", has_no_changes=True
    )
    decision = decision_on(agreement)
    codes: list[RefusalCode] = []
    for change_set_id in (empty.change_set_id, uuid4()):
        with pytest.raises(Refused) as refused:
            await desk.loan_book.decide_change_set(
                DANA, decision.model_copy(update={"change_set_id": change_set_id})
            )
        codes.append(refused.value.code)
    assert codes == ["not_pending", "not_found"]


async def test_a_write_and_its_audit_row_happen_together_or_not_at_all(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    async with desk.owner.begin() as conn:
        await conn.execute(text("REVOKE EXECUTE ON FUNCTION audit.append FROM loanbook_app"))
    with pytest.raises(ProgrammingError, match="permission denied"):
        await desk.decide(agreement)
    assert await desk.count("loanbook.term_versions") == 0

    async with desk.owner.begin() as conn:
        await conn.execute(text("GRANT EXECUTE ON FUNCTION audit.append TO loanbook_app"))
    result = await desk.decide(agreement)
    (event,) = await desk.rows("SELECT * FROM audit.events WHERE tool = 'decide_change_set'")
    assert (event["outcome"], event["actor_name"]) == ("ok", "Dana")
    assert [line["term_version_id"] for line in event["subject_ids"]["lines"]] == [
        line.term_version_id for line in result.lines
    ]
