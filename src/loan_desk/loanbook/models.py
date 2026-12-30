"""What goes into the loan book and what comes out of it."""

import datetime as dt
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from loan_desk.loanbook.values import TermValue, ValueKind

WHOLE_LOAN = "all"  # the facility id for terms that aren't per facility

Id = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]
Text = Annotated[str, Field(min_length=1, max_length=5000)]
Quote = Annotated[str, Field(min_length=10, max_length=5000)]  # long enough to mean something
Sha256 = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
SetStatus = Literal["draft", "pending", "decided", "no_changes", "expired", "withdrawn"]
# What a line would replace: nothing, a written value, a value still waiting for a decision, or
# a value that has been rejected or replaced since, so that the line can't be written.
OldValueStatus = Literal["none", "written", "pending", "out_of_date"]
LineStatus = Literal["pending", "applied", "rejected", "stale", "expired", "withdrawn"]
RefusalCode = Literal[
    "already_decided",
    "already_submitted",
    "already_written",
    "decision_incomplete",
    "has_lines",
    "is_built_on",
    "needs_redo",
    "no_lines",
    "not_found",
    "not_pending",
    "nothing_to_remove",
    "out_of_order",
    "payload_changed",
    "quote_is_deleted",
    "quote_not_found",
    "self_approval",
    "superseded",
    "unknown_facility",
    "wrong_facility",
    "wrong_kind",
    "wrong_loan",
]


class Refused(Exception):
    """The loan book said no, and wrote nothing but an audit row."""

    def __init__(self, code: RefusalCode, message: str) -> None:
        super().__init__(message)
        self.code: RefusalCode = code


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)


class Actor(_Frozen):
    """Who is calling, and through which program. The loan book trusts its caller for this."""

    subject: str = Field(min_length=1)
    name: str = Field(min_length=1)
    client_id: str = Field(min_length=1)


# --- What the agent sends ---------------------------------------------------------------


class ProposedLine(_Frozen):
    """One changed term."""

    facility_id: Id = Field(description="The facility, or 'all' for a term of the whole loan.")
    term_key: Id
    new_value: TermValue = Field(
        description="Of the kind that the term takes, or of kind 'removed' when the filing "
        "deletes the term. Numbers with a decimal part are strings, such as '6.50'."
    )
    effective_from: dt.date | None = Field(
        default=None,
        description="The first day the new value applies. Leave it out only when the change waits "
        "for conditions to be met.",
    )
    source_section: Text = Field(description="The section_id that the quote is from.")
    source_quote: Quote = Field(description="The words that make the change, copied exactly.")
    agent_reason: Text = Field(description="One sentence for the person who decides.")


class ProposedFacility(_Frozen):
    facility_id: Id
    name: Text
    source_quote: Quote


# --- What the approver sees and sends back ----------------------------------------------


class ChangeLine(_Frozen):
    change_id: UUID
    facility_id: str
    facility_name: str
    term_key: str
    term_label: str
    new_facility_quote: str | None  # set when approving the line also adds its facility
    old_value: TermValue | None
    old_value_status: OldValueStatus
    new_value: TermValue
    effective_from: dt.date | None
    decided_effective_from: dt.date | None
    base_term_version_id: int | None
    base_change_id: UUID | None
    source_section: str
    source_quote: str
    quotes_deleted_text: bool = False  # words that the filing strikes out, for a removed term
    agent_reason: str
    status: LineStatus
    reject_reason: str | None

    @property
    def is_conditional(self) -> bool:
        return self.effective_from is None


class ChangeSet(_Frozen):
    change_set_id: UUID
    loan_id: str
    document_id: str
    document_order: int
    job_id: UUID
    revision: int
    proposed_by: str
    proposed_by_name: str
    status: SetStatus
    payload_sha256: Sha256 | None
    facilities: tuple[ProposedFacility, ...]
    lines: tuple[ChangeLine, ...]


class LineDecision(_Frozen):
    change_id: UUID
    is_approved: bool
    effective_from: dt.date | None = None  # only for an approved conditional line
    reject_reason: str | None = None  # only for a rejected line


class Decision(_Frozen):
    change_set_id: UUID
    payload_sha256: str  # from the form, so the approver decides on what they saw
    lines: tuple[LineDecision, ...]


class LineOutcome(_Frozen):
    change_id: UUID
    status: LineStatus
    term_version_id: int | None


class DecisionResult(_Frozen):
    change_set_id: UUID
    decided_by_name: str
    decided_at: dt.datetime
    lines: tuple[LineOutcome, ...]


# --- The record ---------------------------------------------------------------------------


class Loan(_Frozen):
    loan_id: Id
    borrower: Text
    title: Text


class Facility(_Frozen):
    facility_id: Id
    name: Text


class TermDefinition(_Frozen):
    term_key: Id
    label: Text
    value_kind: ValueKind
    is_per_facility: bool


class TrackedTerms(_Frozen):
    """What the loan book keeps for a loan."""

    terms: tuple[TermDefinition, ...]
    facilities: tuple[Facility, ...]


class LoanTerm(_Frozen):
    """One term as it stands on a date, with where it came from and who approved it."""

    facility_id: str
    facility_name: str
    term_key: str
    term_label: str
    value: TermValue
    starts: dt.date
    ends: dt.date | None  # the first day it no longer applies
    document_id: str
    source_section: str
    source_quote: str
    quotes_deleted_text: bool = False
    approved_by_name: str
    approver_signed_in: bool  # false for a name that was only typed, before phase 6
    approved_at: dt.datetime
