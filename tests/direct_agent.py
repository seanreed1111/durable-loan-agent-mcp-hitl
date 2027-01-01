"""An AgentRunner that follows the script straight on the loan book: no model, no servers.

It gives the tests of the loan book their proposals in a few milliseconds. The real loop is tested
in ``tests/integration/test_agent_loop.py``.
"""

from collections.abc import Sequence
from decimal import Decimal
from uuid import UUID

from loan_desk.agent.scripted import Script
from loan_desk.jobs.filing_loop import MAX_ATTEMPTS, FilingLoop
from loan_desk.jobs.questions import Question
from loan_desk.jobs.steps import MemoryJobRecord
from loan_desk.loanbook.models import Actor, ChangeSet
from loan_desk.ports import (
    AgentRunner,
    Checkpoint,
    FilingTask,
    JobBook,
    JobFilings,
    JobRun,
    ProposalBook,
    RunLog,
)


class DirectAgent:
    def __init__(self, script: Script, loan_book: ProposalBook) -> None:
        self._script = {filing.document_id: filing for filing in script.filings}
        self.told: list[str] = []  # the state of the job, as it was with each filing
        self._loan_book = loan_book

    async def work_on(
        self,
        task: FilingTask,
        checkpoint: Checkpoint,
        log: RunLog,
        *,
        max_usd: Decimal | None = None,
    ) -> str:
        run, document_id = task.run, task.filing.document_id
        filing = self._script[document_id]
        told = "\n\n".join((task.redo or "", task.job_state))
        self.told.append(task.job_state)
        if filing.question and filing.answer_in(told) is None:
            return await self.ask(checkpoint, document_id, filing.question)
        names = (run.actor, run.job_id, run.loan_id, document_id)
        lines, facilities = filing.proposal(told)
        if lines:
            await self._loan_book.propose_changes(*names, lines, facilities, epoch=run.epoch)
        await self._loan_book.submit_change_set(*names, has_no_changes=not lines, epoch=run.epoch)
        return await checkpoint.finish_filing(document_id)

    async def ask(self, checkpoint: Checkpoint, document_id: str, question: Question) -> str:
        return await checkpoint.ask_person(document_id, question)


async def go_through(
    agent: AgentRunner,
    book: JobBook,
    filings: JobFilings,
    actor: Actor,
    job_id: UUID,
    loan_id: str,
    max_attempts: int = MAX_ATTEMPTS,
) -> Sequence[ChangeSet]:
    """Have an agent do every filing of a loan, as `desk demo run` does."""
    loop = FilingLoop(agent, book, filings, MemoryJobRecord(), max_attempts=max_attempts)
    return (await loop.run(JobRun(actor, job_id, loan_id))).submitted
