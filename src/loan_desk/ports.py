"""The parts that can be swapped, as Protocols.

Every implementation of one passes the same contract tests, in ``tests/contracts.py``.
"""

import datetime as dt
from collections.abc import Sequence
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from loan_desk.loanbook.models import (
    Actor,
    ChangeSet,
    Decision,
    DecisionResult,
    Loan,
    LoanTerm,
    ProposedFacility,
    ProposedLine,
    SetStatus,
)


class Filing(BaseModel):
    model_config = ConfigDict(frozen=True)

    document_id: str
    document_order: int
    title: str
    dated: dt.date


class Section(BaseModel):
    model_config = ConfigDict(frozen=True)

    section_id: str
    heading: str
    text: str  # the current text, heading included: words that a redline deletes are left out


class Clock(Protocol):
    def now(self) -> dt.datetime:
        """The time, in UTC."""
        ...


class FilingStore(Protocol):
    async def list_filings(self, loan_id: str) -> Sequence[Filing]:
        """The loan's filings in filing order. An unknown loan has none."""
        ...

    async def list_sections(self, loan_id: str, document_id: str) -> Sequence[Section]:
        """The sections of one filing, in order. An unknown filing has none."""
        ...


class ProposalBook(Protocol):
    """All of the loan book that the agent is given. Approving isn't in it."""

    async def propose_changes(
        self,
        actor: Actor,
        job_id: UUID,
        loan_id: str,
        document_id: str,
        lines: Sequence[ProposedLine],
        facilities: Sequence[ProposedFacility] = (),
    ) -> ChangeSet:
        """Save lines in the draft for one filing. Safe to repeat."""
        ...

    async def submit_change_set(
        self,
        actor: Actor,
        job_id: UUID,
        loan_id: str,
        document_id: str,
        *,
        has_no_changes: bool = False,
    ) -> ChangeSet:
        """Freeze the draft so a person can decide on it. Safe to repeat."""
        ...


class LoanBook(ProposalBook, Protocol):
    async def list_loans(self) -> Sequence[Loan]: ...

    async def get_change_sets(
        self, loan_id: str, *, status: SetStatus | None = None
    ) -> Sequence[ChangeSet]:
        """Proposals in filing order."""
        ...

    async def decide_change_set(self, actor: Actor, decision: Decision) -> DecisionResult:
        """The only way to write a loan term. Safe to repeat."""
        ...

    async def get_terms(self, loan_id: str, as_of: dt.date) -> Sequence[LoanTerm]: ...


class AgentReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    change_sets: tuple[ChangeSet, ...]


class AgentRunner(Protocol):
    async def run(self, actor: Actor, job_id: UUID, loan_id: str) -> AgentReport:
        """Read every filing of the loan and submit one change set for each. Safe to repeat."""
        ...
