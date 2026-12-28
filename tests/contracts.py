"""What every implementation of a Protocol in ``loan_desk.ports`` has to do.

A new implementation calls the same check from its own test.
"""

import datetime as dt
from uuid import uuid4

from loan_desk.loanbook.models import Actor, Decision, LineDecision
from loan_desk.ports import AgentRunner, Clock, FilingStore, LoanBook


def check_clock(clock: Clock) -> None:
    now = clock.now()
    assert now.utcoffset() == dt.timedelta(0)
    assert clock.now() >= now


async def check_filing_store(store: FilingStore, loan_id: str) -> None:
    filings = await store.list_filings(loan_id)
    assert filings
    orders = [filing.document_order for filing in filings]
    assert orders == sorted(set(orders))
    assert len({filing.document_id for filing in filings}) == len(filings)
    for filing in filings:
        sections = await store.list_sections(loan_id, filing.document_id)
        assert sections
        assert all(section.text for section in sections)
        assert len({section.section_id for section in sections}) == len(sections)
    assert await store.list_filings("no-such-loan") == []
    assert await store.list_sections(loan_id, "no-such-filing") == []
    assert await store.list_sections("no-such-loan", filings[0].document_id) == []


async def check_agent_runner(agent: AgentRunner, store: FilingStore, actor: Actor) -> None:
    """One submitted set for each filing, and running the same job again changes nothing."""
    loan_id, job_id = "tiny-loan", uuid4()
    first = await agent.run(actor, job_id, loan_id)
    filings = await store.list_filings(loan_id)
    assert [s.document_id for s in first.change_sets] == [f.document_id for f in filings]
    assert {s.status for s in first.change_sets} <= {"pending", "no_changes"}
    assert await agent.run(actor, job_id, loan_id) == first


async def check_loan_book(
    loan_book: LoanBook, agent: AgentRunner, analyst: Actor, approver: Actor
) -> None:
    """A proposal writes nothing, its approval does, and the record names the approver."""
    loan_id, today = "tiny-loan", dt.date(2026, 12, 28)
    assert loan_id in {loan.loan_id for loan in await loan_book.list_loans()}

    first = (await agent.run(analyst, uuid4(), loan_id)).change_sets[0]
    assert first in await loan_book.get_change_sets(loan_id, status="pending")
    assert await loan_book.get_terms(loan_id, today) == []

    assert first.payload_sha256 is not None
    decision = Decision(
        change_set_id=first.change_set_id,
        payload_sha256=first.payload_sha256,
        lines=tuple(LineDecision(change_id=x.change_id, is_approved=True) for x in first.lines),
    )
    result = await loan_book.decide_change_set(approver, decision)
    assert await loan_book.decide_change_set(approver, decision) == result

    terms = await loan_book.get_terms(loan_id, today)
    assert {t.term_key for t in terms} == {line.term_key for line in first.lines}
    assert {t.approved_by_name for t in terms} == {approver.name}
    assert {t.source_quote for t in terms} == {line.source_quote for line in first.lines}
