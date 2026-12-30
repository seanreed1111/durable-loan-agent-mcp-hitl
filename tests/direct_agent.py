"""An AgentRunner that follows the script straight on the loan book: no model, no servers.

It gives the tests of the loan book their proposals in a few milliseconds. The real loop is tested
in ``tests/integration/test_agent_loop.py``.
"""

from decimal import Decimal
from uuid import UUID

from loan_desk.agent.scripted import Script
from loan_desk.loanbook.models import Actor, ChangeSet
from loan_desk.ports import AgentReport, FilingStore, ProposalBook, RunLog


class DirectAgent:
    def __init__(self, script: Script, filings: FilingStore, loan_book: ProposalBook) -> None:
        self._script = {filing.document_id: filing for filing in script.filings}
        self._filings = filings
        self._loan_book = loan_book

    async def run(
        self,
        actor: Actor,
        job_id: UUID,
        loan_id: str,
        *,
        log: RunLog | None = None,
        max_usd: Decimal | None = None,
    ) -> AgentReport:
        change_sets: list[ChangeSet] = []
        for filing in await self._filings.list_filings(loan_id):
            found = self._script[filing.document_id]
            if log is not None:
                await log.filing_started(filing.document_id)
            if found.lines:
                await self._loan_book.propose_changes(
                    actor, job_id, loan_id, filing.document_id, found.lines, found.facilities
                )
            change_sets.append(
                await self._loan_book.submit_change_set(
                    actor,
                    job_id,
                    loan_id,
                    filing.document_id,
                    has_no_changes=not found.lines,
                )
            )
            if log is not None:
                await log.filing_submitted(change_sets[-1])
        return AgentReport(change_sets=tuple(change_sets))
