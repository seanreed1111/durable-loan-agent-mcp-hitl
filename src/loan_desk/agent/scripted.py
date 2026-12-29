"""An agent that follows a script. It costs nothing and always proposes the same changes.

It stands in for a model: it goes through the loan's filings in order and proposes what the
script says about each. It doesn't understand the text. The loan book treats it like any other
agent, so a quote that isn't in the filing is refused. Phase 3 puts a real agent loop here.
"""

import tomllib
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from loan_desk.loanbook.models import Actor, ChangeSet, ProposedFacility, ProposedLine
from loan_desk.ports import AgentReport, FilingStore, ProposalBook


class ScriptedFiling(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    document_id: str
    facilities: tuple[ProposedFacility, ...] = ()
    lines: tuple[ProposedLine, ...] = ()


class Script(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    filings: tuple[ScriptedFiling, ...]


def read_script(path: Path) -> Script:
    return Script.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))


class ScriptedAgent:
    """Works through every filing without waiting for approvals in between."""

    def __init__(self, script: Script, filings: FilingStore, loan_book: ProposalBook) -> None:
        self._script = {filing.document_id: filing for filing in script.filings}
        self._filings = filings
        self._loan_book = loan_book

    async def run(self, actor: Actor, job_id: UUID, loan_id: str) -> AgentReport:
        change_sets: list[ChangeSet] = []
        for filing in await self._filings.list_filings(loan_id):
            found = self._script.get(filing.document_id)
            if found is None:
                raise LookupError(f"The script has nothing for {filing.document_id}.")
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
        return AgentReport(change_sets=tuple(change_sets))
