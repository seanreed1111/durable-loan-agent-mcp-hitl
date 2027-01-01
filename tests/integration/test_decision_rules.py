"""The rules about which decision counts, and about what the agent has to do again.

They follow section 9 of the plan. The rules that are as old as the loan book are tested in
``test_decisions.py``, and ``test_jobs_and_decisions.py`` has what a decision does to a job.
"""

import datetime as dt
from uuid import UUID, uuid4

import pytest

from loan_desk.agent.scripted import read_script
from loan_desk.loanbook.models import (
    CONDITIONS_NOT_MET,
    ChangeSet,
    DecisionResult,
    LineDecision,
    ProposedLine,
    RefusalCode,
    Refused,
)
from loan_desk.loanbook.service import PostgresLoanBook
from loan_desk.loanbook.values import MaturityValue
from tests.integration.conftest import Desk, decision_on
from tests.support import ALICE, BOB, DANA, LOAN, TINY_LOAN_SCRIPT, ZOE, FixedClock

pytestmark = pytest.mark.integration

AGREEMENT, FIRST, SECOND = "credit-agreement", "amendment-1", "amendment-2"
MATURITY, MARGIN, LIQUIDITY = 0, 1, 2  # the lines of the agreement
MET = dt.date(2026, 8, 15)
NOON = dt.datetime(2027, 1, 4, 17, tzinfo=dt.UTC)
HOUR = dt.timedelta(hours=1)


def answers(
    change_set: ChangeSet, *rejected: int, reason: str = "No.", met: dt.date | None = MET
) -> list[LineDecision]:
    """Approves every line but those with these numbers."""
    return [
        LineDecision(change_id=line.change_id, is_approved=False, reject_reason=reason)
        if number in rejected
        else LineDecision(
            change_id=line.change_id,
            is_approved=True,
            effective_from=met if line.is_conditional else None,
        )
        for number, line in enumerate(change_set.lines)
    ]


async def decide(
    desk: Desk, change_set: ChangeSet, *rejected: int, reason: str = "No."
) -> DecisionResult:
    return await desk.decide(change_set, *answers(change_set, *rejected, reason=reason))


async def refusal(desk: Desk, change_set: ChangeSet) -> RefusalCode:
    with pytest.raises(Refused) as refused:
        await decide(desk, change_set)
    return refused.value.code


async def latest(desk: Desk) -> dict[str, ChangeSet]:
    """The job's newest proposal for each filing."""
    found = await desk.loan_book.get_change_sets(LOAN)
    return {
        s.document_id: s
        for s in sorted(found, key=lambda s: s.revision)
        if s.job_id == desk.job_id and s.status != "withdrawn"
    }


def statuses(change_set: ChangeSet) -> list[str]:
    return [line.status for line in change_set.lines]


async def propose_maturity(
    desk: Desk, year: int, *, job_id: UUID, filing: str = AGREEMENT
) -> ChangeSet:
    """One line for the maturity date, in a proposal that is submitted."""
    quote = {
        AGREEMENT: ("1.1", '"Maturity Date" means, for the Initial Term Loan, January 16, 2027.'),
        FIRST: ("1", '"Maturity Date" means, for the Initial Term Loan, January 16, 2028.'),
    }[filing]
    line = ProposedLine(
        facility_id="initial",
        term_key="maturity_date",
        new_value=MaturityValue(date=dt.date(year, 1, 16)),
        effective_from=dt.date(2024 if filing == AGREEMENT else 2025, 3, 14),
        source_section=quote[0],
        source_quote=quote[1],
        agent_reason="For the test.",
    )
    await desk.loan_book.propose_changes(ALICE, job_id, LOAN, filing, [line])
    return await desk.loan_book.submit_change_set(ALICE, job_id, LOAN, filing)


# --- Oldest filing first ----------------------------------------------------------------


async def test_a_filing_waits_until_every_earlier_one_is_settled(desk: Desk) -> None:
    await desk.run_agent()
    agreement, first, second = await desk.loan_book.get_change_sets(LOAN)
    assert [s.held_up_by for s in (agreement, first, second)] == [
        (),
        (AGREEMENT,),
        (AGREEMENT, FIRST),
    ]
    assert await refusal(desk, first) == "earlier_filing_open"
    assert await refusal(desk, second) == "earlier_filing_open"
    await decide(desk, agreement, MARGIN)  # decided, but the agent has to do a part again
    assert await refusal(desk, second) == "earlier_filing_open"
    untouched = await propose_maturity(desk, 2030, job_id=uuid4(), filing=FIRST)
    (now,) = [s for s in await desk.loan_book.get_change_sets(LOAN) if _is_same(s, untouched)]
    assert now.held_up_by == (AGREEMENT,)
    assert await refusal(desk, untouched) == "earlier_filing_open"
    assert {v["document_id"] for v in await _written(desk)} == {AGREEMENT}


def _is_same(one: ChangeSet, other: ChangeSet) -> bool:
    return one.change_set_id == other.change_set_id


async def _written(desk: Desk):
    return await desk.rows(
        "SELECT s.document_id, v.term_key, v.facility_id, v.value FROM loanbook.term_versions v "
        "JOIN loanbook.proposed_changes c USING (change_id) "
        "JOIN loanbook.change_sets s USING (change_set_id) ORDER BY v.term_version_id"
    )


async def test_an_expired_or_unread_filing_holds_up_the_later_ones(desk: Desk) -> None:
    clock = FixedClock(NOON)
    desk.loan_book = PostgresLoanBook(desk.app, desk.filings, clock)
    job_id = uuid4()
    later = await propose_maturity(desk, 2028, job_id=job_id, filing=FIRST)
    assert await refusal(desk, later) == "earlier_filing_open"  # nobody has read the agreement
    await propose_maturity(desk, 2027, job_id=job_id)
    clock.moment += 73 * HOUR
    later = await desk.loan_book.renew_change_set(
        DANA, (await propose_maturity(desk, 2029, job_id=uuid4(), filing=FIRST)).change_set_id
    )
    assert await refusal(desk, later) == "earlier_filing_open"


async def test_a_filing_is_only_decided_once_whichever_job_it_came_from(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    other = await propose_maturity(desk, 2027, job_id=uuid4())
    await decide(desk, agreement)
    assert await refusal(desk, other) == "needs_redo"  # the same term, so it is out of date
    async with desk.owner.begin() as conn:
        await conn.exec_driver_sql(
            "UPDATE loanbook.proposed_changes SET status = 'pending' WHERE status = 'stale'"
        )
    assert await refusal(desk, other) == "already_settled"
    with pytest.raises(Refused, match="settled already, by another job") as refused:
        await propose_maturity(desk, 2031, job_id=uuid4())
    assert refused.value.code == "already_settled"


# --- Time -------------------------------------------------------------------------------


@pytest.fixture
def clock(desk: Desk) -> FixedClock:
    clock = FixedClock(NOON)
    desk.loan_book = PostgresLoanBook(desk.app, desk.filings, clock, approval_ttl=72 * HOUR)
    desk.agent._loan_book = desk.loan_book
    return clock


async def test_a_proposal_runs_out_to_the_second(desk: Desk, clock: FixedClock) -> None:
    agreement, *_ = await desk.run_agent()
    assert agreement.expires_at == NOON + 72 * HOUR
    clock.moment += 72 * HOUR
    assert {s.status for s in (await latest(desk)).values()} == {"expired"}
    assert await desk.loan_book.get_change_sets(LOAN, status="pending") == []
    assert await refusal(desk, agreement) == "expired"
    assert await _written(desk) == []
    clock.moment -= dt.timedelta(seconds=1)
    assert statuses(agreement) == ["pending"] * 3
    await decide(desk, agreement)


async def test_a_decision_from_before_the_end_counts_when_it_arrives_later(
    desk: Desk, clock: FixedClock
) -> None:
    agreement, *_ = await desk.run_agent()
    clock.moment += 80 * HOUR
    for stored_at, counts in ((NOON + 72 * HOUR, False), (NOON + 71 * HOUR, True)):
        sent = decision_on(agreement).model_copy(update={"stored_at": stored_at})
        if counts:
            assert (await desk.loan_book.decide_change_set(DANA, sent)).lines
        else:
            with pytest.raises(Refused) as refused:
                await desk.loan_book.decide_change_set(DANA, sent)
            assert refused.value.code == "expired"


async def test_a_decision_cant_be_dated_ahead(desk: Desk, clock: FixedClock) -> None:
    agreement, *_ = await desk.run_agent()
    sent = decision_on(agreement).model_copy(update={"stored_at": NOON + 1000 * HOUR})
    result = await desk.loan_book.decide_change_set(DANA, sent)
    assert result.decided_at == NOON


async def test_renewing_gives_new_time_and_changes_nothing_else(
    desk: Desk, clock: FixedClock
) -> None:
    agreement, *_ = await desk.run_agent()
    early = await desk.loan_book.renew_change_set(BOB, agreement.change_set_id)
    assert early == agreement  # it hasn't run out, so there is nothing to renew
    clock.moment += 100 * HOUR
    renewed = await desk.loan_book.renew_change_set(BOB, agreement.change_set_id)
    assert renewed.expires_at == NOON + 172 * HOUR
    assert renewed.model_copy(update={"expires_at": agreement.expires_at}) == agreement
    logged = await desk.rows("SELECT * FROM audit.events WHERE tool = 'renew_change_set'")
    assert [(e["actor_name"], e["outcome"]) for e in logged] == [("Bob", "ok")]
    await decide(desk, renewed)


async def test_what_can_and_cant_be_renewed(desk: Desk, clock: FixedClock) -> None:
    agreement, first, _ = await desk.run_agent()
    clock.moment += 73 * HOUR
    with pytest.raises(Refused) as refused:
        await desk.loan_book.renew_change_set(BOB, uuid4())
    assert refused.value.code == "not_found"
    await desk.loan_book.renew_change_set(BOB, agreement.change_set_id)
    await decide(desk, agreement, MATURITY)
    for change_set, code in ((agreement, "not_pending"), (first, "needs_redo")):
        with pytest.raises(Refused) as refused:
            await desk.loan_book.renew_change_set(BOB, change_set.change_set_id)
        assert refused.value.code == code


async def test_what_another_job_has_settled_cant_be_renewed(desk: Desk, clock: FixedClock) -> None:
    other = await propose_maturity(desk, 2027, job_id=uuid4())
    clock.moment += 73 * HOUR
    await desk.settle(AGREEMENT)
    with pytest.raises(Refused) as refused:
        await desk.loan_book.renew_change_set(BOB, other.change_set_id)
    assert refused.value.code == "already_settled"


async def test_conditions_cant_have_been_met_on_a_day_to_come(
    desk: Desk, clock: FixedClock
) -> None:
    """It is midday in New York on January 4."""
    for change_set in (await desk.run_agent())[:2]:
        await decide(desk, change_set)
    second = (await latest(desk))[SECOND]
    tomorrow = dt.date(2027, 1, 5)
    with pytest.raises(Refused, match="That day is still to come") as refused:
        await desk.decide(second, *answers(second, met=tomorrow))
    assert refused.value.code == "decision_incomplete"
    await desk.decide(second, *answers(second, met=tomorrow - dt.timedelta(days=1)))


# --- What is done again -----------------------------------------------------------------


async def test_rejecting_a_line_opens_a_redo_for_it_and_for_what_builds_on_it(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    result = await decide(desk, agreement, MATURITY)
    assert result.filings_to_redo == (AGREEMENT, FIRST, SECOND)
    assert result.filings_undecided == ()
    now = await latest(desk)
    assert now[AGREEMENT].redo_status == "open"
    assert statuses(now[AGREEMENT]) == ["rejected", "applied", "applied"]
    # Amendment 1 moves that date, and amendment 2 moves the one of amendment 1.
    assert statuses(now[FIRST]) == ["stale", "pending"]
    assert statuses(now[SECOND]) == ["stale", "pending", "pending"]


async def test_the_answer_closes_the_redo_when_it_is_decided_and_not_before(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    await decide(desk, agreement, LIQUIDITY)
    await desk.run_agent()
    now = (await latest(desk))[AGREEMENT]
    assert [(str(x.new_value), x.status) for x in now.lines] == [
        ("USD 5,000,000, on the last day of each fiscal quarter", "pending")
    ]
    assert (now.revision, now.rework_no) == (2, 1)
    open_ones = "SELECT document_id FROM loanbook.change_sets WHERE redo_status = 'open'"
    assert [r["document_id"] for r in await desk.rows(open_ones)] == [AGREEMENT]
    await decide(desk, now)
    assert await desk.rows(open_ones) == []
    assert not (await latest(desk))[FIRST].held_up_by


async def test_a_line_that_goes_out_of_date_without_a_rejection_is_done_again_too(
    desk: Desk,
) -> None:
    """An earlier filing was read late, so a later one didn't know of it."""
    agreement, *_ = await desk.run_agent()
    await desk.loan_book.withdraw_change_set(ALICE, desk.job_id, LOAN, SECOND)
    await desk.loan_book.withdraw_change_set(ALICE, desk.job_id, LOAN, FIRST)
    await propose_maturity(desk, 2028, job_id=desk.job_id, filing=FIRST)
    await desk.loan_book.withdraw_change_set(ALICE, desk.job_id, LOAN, FIRST)
    job_id = uuid4()
    first = await propose_maturity(desk, 2028, job_id=job_id, filing=FIRST)
    assert first.lines[0].old_value_status == "none"
    await propose_maturity(desk, 2027, job_id=job_id)  # the agreement, which comes before it
    (now,) = [
        s
        for s in await desk.loan_book.get_change_sets(LOAN)
        if s.change_set_id == first.change_set_id
    ]
    assert statuses(now) == ["stale"]
    assert now.status == "pending"
    again = await propose_maturity(desk, 2028, job_id=job_id, filing=FIRST)
    assert (again.revision, again.rework_no) == (2, 0)  # nobody has said no
    assert str(again.lines[0].old_value) == "2027-01-16"
    assert agreement.status == "pending"


async def test_good_lines_are_carried_over_when_a_proposal_is_replaced(desk: Desk) -> None:
    agreement, first, _ = await desk.run_agent()
    await decide(desk, agreement, LIQUIDITY)
    before = (await latest(desk))[SECOND]
    assert statuses(before) == ["pending", "pending", "stale"]
    await desk.run_agent()
    now = (await latest(desk))[SECOND]
    assert statuses(now) == ["pending"] * 3
    same = {"new_value", "term_key", "facility_id", "effective_from", "source_quote"}
    kept = {(x.term_key, x.facility_id): x for x in now.lines}
    for line in before.lines[:2]:
        twin = kept[line.term_key, line.facility_id]
        assert twin.model_dump(include=same) == line.model_dump(include=same)
    (old,) = [
        s
        for s in await desk.loan_book.get_change_sets(LOAN)
        if s.change_set_id == before.change_set_id
    ]
    assert old.status == "withdrawn"
    # Amendment 1 was never touched, and it can be decided next, and then this one.
    await decide(desk, (await latest(desk))[AGREEMENT])
    assert (await latest(desk))[FIRST] == first.model_copy(
        update={"held_up_by": (), "lines": (await latest(desk))[FIRST].lines}
    )
    await decide(desk, (await latest(desk))[FIRST])
    await decide(desk, (await latest(desk))[SECOND])
    assert len(await _written(desk)) == 8


async def test_what_builds_on_a_line_that_was_carried_over_stays_good(desk: Desk) -> None:
    """Amendment 1 changes the margin and the maturity date. Only its margin has to be done again,
    and amendment 2 builds on its maturity date."""
    agreement, first, _ = await desk.run_agent()
    await decide(desk, agreement, MARGIN)
    assert sorted(statuses((await latest(desk))[FIRST])) == ["pending", "stale"]
    await desk.run_agent()
    now = await latest(desk)
    assert now[FIRST].revision == 2
    assert now[FIRST].change_set_id != first.change_set_id
    assert set(statuses(now[SECOND])) == {"pending"}
    assert now[SECOND].revision == 1
    for name in (FIRST, SECOND):
        await decide(desk, (await latest(desk))[name])
    assert set(statuses((await latest(desk))[SECOND])) == {"applied"}


async def test_having_nothing_better_settles_the_filing(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    await decide(desk, agreement, MARGIN)
    empty = await desk.loan_book.submit_change_set(
        ALICE, desk.job_id, LOAN, AGREEMENT, has_no_changes=True
    )
    assert (empty.status, empty.revision) == ("no_changes", 2)
    assert (await latest(desk))[FIRST].held_up_by == ()
    redos = await desk.rows("SELECT redo_status FROM loanbook.change_sets WHERE revision = 1")
    assert {r["redo_status"] for r in redos} == {"none", "closed"}


async def test_the_third_rejection_is_the_last(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    await decide(desk, agreement, MATURITY)
    for year, rework_no in ((2031, 1), (2032, 2)):
        tried = await propose_maturity(desk, year, job_id=desk.job_id)
        assert tried.rework_no == rework_no
        result = await decide(desk, tried, 0)
    assert AGREEMENT not in result.filings_to_redo
    now = (await latest(desk))[AGREEMENT]
    assert (now.status, now.redo_status) == ("decided", "none")
    assert (await latest(desk))[FIRST].held_up_by == ()
    for job_id in (desk.job_id, uuid4()):
        with pytest.raises(Refused):
            await propose_maturity(desk, 2033, job_id=job_id)


async def test_the_third_rejection_drops_only_what_was_rejected(desk: Desk) -> None:
    """Another line is found to be out of date in that same decision. Nobody has said no to it."""
    lines = [
        ProposedLine.model_validate(line.model_dump(exclude={"mistake", "only_if"}))
        for line in read_script(TINY_LOAN_SCRIPT).filings[1].lines
    ]
    await decide(desk, (await desk.run_agent())[0])
    names = (ALICE, desk.job_id, LOAN, FIRST)
    for _ in range(2):
        await decide(desk, (await latest(desk))[FIRST], 0, 1)
        await desk.loan_book.propose_changes(*names, lines)
        await desk.loan_book.submit_change_set(*names)
    async with desk.owner.begin() as conn:  # as if it built on something else
        await conn.exec_driver_sql("SET LOCAL session_replication_role = replica")  # no triggers
        await conn.exec_driver_sql(
            "UPDATE loanbook.proposed_changes SET base_term_version_id = NULL "
            "WHERE term_key = 'maturity_date' AND status = 'pending' "
            "AND base_term_version_id IS NOT NULL"
        )
    result = await decide(desk, (await latest(desk))[FIRST], 1)
    assert [line.status for line in result.lines] == ["stale", "rejected"]
    assert FIRST in result.filings_to_redo
    with pytest.raises(Refused) as refused:
        await desk.loan_book.propose_changes(*names, lines[1:])
    assert refused.value.code == "rejected_for_good"
    await desk.loan_book.propose_changes(*names, lines[:1])
    await desk.loan_book.submit_change_set(*names)
    result = await decide(desk, (await latest(desk))[FIRST])
    assert [line.status for line in result.lines] == ["applied"]


async def test_conditions_that_wont_be_met_settle_the_line_at_once(desk: Desk) -> None:
    await decide(desk, (await desk.run_agent())[0])
    await decide(desk, (await latest(desk))[FIRST])
    second = (await latest(desk))[SECOND]
    result = await decide(desk, second, 2, reason=CONDITIONS_NOT_MET)
    assert result.filings_to_redo == ()
    assert (await latest(desk))[SECOND].redo_status == "none"


async def test_only_a_conditional_line_can_be_rejected_for_its_conditions(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    with pytest.raises(Refused) as refused:
        await decide(desk, agreement, MATURITY, reason=CONDITIONS_NOT_MET)
    assert refused.value.code == "decision_incomplete"


@pytest.mark.parametrize("has_proposed_again", [False, True])
async def test_the_next_job_picks_up_what_a_cancelled_one_had_to_do_again(
    desk: Desk, has_proposed_again: bool
) -> None:
    await decide(desk, (await desk.run_agent())[0], LIQUIDITY)
    if has_proposed_again:
        await desk.run_agent()  # and then nobody decides on it
    for name in (SECOND, FIRST, AGREEMENT)[: 3 if has_proposed_again else 2]:
        await desk.loan_book.withdraw_change_set(ALICE, desk.job_id, LOAN, name)
    desk.job_id = uuid4()
    agreement, *_ = await desk.run_agent()
    assert [x.term_key for x in agreement.lines] == ["minimum_liquidity"]
    assert str(agreement.lines[0].new_value).startswith("USD 5,000,000")
    for name in (AGREEMENT, FIRST, SECOND):
        await decide(desk, (await latest(desk))[name])
    assert len(await _written(desk)) == 8


async def test_nobody_else_can_answer_a_redo(desk: Desk) -> None:
    agreement, *_ = await desk.run_agent()
    await decide(desk, agreement, LIQUIDITY)
    await desk.loan_book.submit_change_set(ZOE, desk.job_id, LOAN, FIRST, has_no_changes=True)
    now = (await latest(desk))[AGREEMENT]
    assert now.redo_status == "open"
