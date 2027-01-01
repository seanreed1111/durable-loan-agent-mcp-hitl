"""What goes into the loan book and what comes out of it."""

import datetime as dt
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from loan_desk.loanbook.values import RateStepsValue, TermValue, ValueKind

WHOLE_LOAN = "all"  # the facility id for terms that aren't per facility

Id = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]
Text = Annotated[str, Field(min_length=1, max_length=5000)]
Quote = Annotated[str, Field(min_length=10, max_length=5000)]  # long enough to mean something
# A person's words. Postgres can't store a NUL.
Reason = Annotated[str, Field(max_length=2000, pattern=r"^[^\x00]*$")]
Sha256 = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
SetStatus = Literal["draft", "pending", "decided", "no_changes", "expired", "withdrawn"]
# What a line would replace: nothing, a written value, a value still waiting for a decision, or
# a value that has been rejected or replaced since, so that the line can't be written.
OldValueStatus = Literal["none", "written", "pending", "out_of_date"]
LineStatus = Literal["pending", "applied", "rejected", "stale", "expired", "withdrawn"]
# Whether part of a decided set has to be proposed again. It closes when what the agent answers is
# decided too, or is that there is nothing better.
RedoStatus = Literal["none", "open", "closed"]
# The one reason that settles a rejected line at once. It is for conditions that won't be met.
CONDITIONS_NOT_MET = "conditions_not_met"
LONGEST_RATE_TYPE = 100
MOST_REWORKS = 2  # after that, a rejected line isn't proposed again
RefusalCode = Literal[
    "already_decided",
    "already_settled",
    "already_submitted",
    "already_written",
    "decision_incomplete",
    "earlier_filing_open",
    "expired",
    "has_lines",
    "is_built_on",
    "job_ended",
    "needs_redo",
    "no_lines",
    "not_found",
    "not_pending",
    "nothing_to_remove",
    "out_of_order",
    "payload_changed",
    "quote_is_deleted",
    "quote_not_found",
    "rejected_for_good",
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

    @field_validator("new_value")
    @classmethod
    def _a_rate_has_a_plain_name(cls, value: TermValue) -> TermValue:
        """One step could otherwise be made to look like two. Only for what is new: what is stored
        already has to stay readable."""
        for step in value.steps if isinstance(value, RateStepsValue) else ():
            if len(step.rate_type) > LONGEST_RATE_TYPE or not {*";%+\n"}.isdisjoint(step.rate_type):
                raise ValueError("A rate_type is only a name, such as Term SOFR.")
        return value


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


class LeftOut(_Frozen):
    """A change that the agent wanted to propose and couldn't, because it would come too late: the
    term has been changed on a later day already. Nobody decides on it, but people should know."""

    facility_id: str
    facility_name: str  # its id, if the loan has no such facility yet
    term_key: str
    term_label: str
    new_value: TermValue
    reason: str


class ChangeSet(_Frozen):
    """What one job proposes for one filing. It is ``expired`` once ``expires_at`` has passed
    without a decision, until an approver renews it."""

    change_set_id: UUID
    loan_id: str
    document_id: str
    document_order: int
    job_id: UUID
    revision: int
    proposed_by: str
    proposed_by_name: str
    status: SetStatus
    redo_status: RedoStatus = "none"
    rework_no: int = 0  # how often a person has sent it back
    expires_at: dt.datetime | None = None
    # The earlier filings that have to be settled first. Only ``get_change_sets`` fills it in.
    held_up_by: tuple[str, ...] = ()
    decided_by_name: str | None = None
    decided_at: dt.datetime | None = None
    payload_sha256: Sha256 | None
    facilities: tuple[ProposedFacility, ...]
    lines: tuple[ChangeLine, ...]
    left_out: tuple[LeftOut, ...] = ()  # of the whole job, for this filing


class NotWritten(BaseModel):
    """A change that didn't become a loan term and won't."""

    model_config = ConfigDict(frozen=True)

    document_id: str
    term: str
    value: str
    why: str


class LineDecision(_Frozen):
    change_id: UUID
    is_approved: bool
    effective_from: dt.date | None = None  # only for an approved conditional line
    reject_reason: Reason | None = None  # only for a rejected line


class Decision(_Frozen):
    change_set_id: UUID
    payload_sha256: str  # from the form, so the approver decides on what they saw
    lines: tuple[LineDecision, ...]
    # When the desk stored it. Delivering it may take longer, and the proposal expire meanwhile.
    stored_at: AwareDatetime | None = None


class LineOutcome(_Frozen):
    change_id: UUID
    status: LineStatus
    term_version_id: int | None


class DecisionResult(_Frozen):
    change_set_id: UUID
    decided_by_name: str
    decided_at: dt.datetime
    lines: tuple[LineOutcome, ...]
    # Where the job stands now: the filings that its agent has to do again, and those that still
    # wait for a person.
    filings_to_redo: tuple[str, ...] = ()
    filings_undecided: tuple[str, ...] = ()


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

    term_version_id: int  # `desk audit show --term-version` traces it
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
