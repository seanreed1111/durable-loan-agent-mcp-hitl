"""The loan book server: reads terms, takes proposals, and writes what a person approves.

The rules are in ``loanbook/service.py``. The person and the job come from the request's headers
and are never arguments, so nothing the model writes can change them. The agent isn't given
``decide_change_set``: see ``agent/options.py``.
"""

import datetime as dt
import functools
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

from loan_desk import __version__
from loan_desk.loanbook.models import (
    ChangeSet,
    Decision,
    DecisionResult,
    LoanTerm,
    ProposedFacility,
    ProposedLine,
    Refused,
    SetStatus,
    TrackedTerms,
)
from loan_desk.loanbook.values import TermValue
from loan_desk.mcp_servers.identity import caller, job_id
from loan_desk.ports import LoanBook

LoanId = Annotated[str, Field(description="The loan, as given in the task.")]
DocumentId = Annotated[str, Field(description="The filing's document_id.")]

_READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_SAFE_TO_REPEAT = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)


class PendingTerm(BaseModel):
    """A change that this job has proposed and nobody has decided on."""

    model_config = ConfigDict(frozen=True)

    document_id: str
    facility_id: str
    term_key: str
    new_value: TermValue
    effective_from: dt.date | None


class Terms(BaseModel):
    model_config = ConfigDict(frozen=True)

    approved: tuple[LoanTerm, ...]
    pending: tuple[PendingTerm, ...]  # in filing order


def refusal(refused: Refused) -> CallToolResult:
    """A refusal as a result the model can read, with the code for a program to act on."""
    return CallToolResult(
        content=[TextContent(type="text", text=f"Refused ({refused.code}): {refused}")],
        structured_content={"refused": refused.code, "message": str(refused)},
        is_error=True,
    )


def _explains_refusals[**P, T](tool: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
    @functools.wraps(tool)
    async def wrapped(*args: P.args, **kwargs: P.kwargs) -> Any:
        try:
            return await tool(*args, **kwargs)
        except Refused as refused:
            return refusal(refused)

    return wrapped


def loan_book_server(loan_book: LoanBook) -> MCPServer:
    server = MCPServer("loanbook", version=__version__, log_level=None)

    @server.tool(annotations=_READ_ONLY)
    async def list_term_definitions(loan_id: LoanId) -> TrackedTerms:
        """The terms to look for, the kind of value each one takes, and the loan's facilities."""
        return await loan_book.get_tracked_terms(loan_id)

    @server.tool(annotations=_READ_ONLY)
    async def get_term_history(
        loan_id: LoanId,
        term_key: str,
        facility_id: Annotated[
            str, Field(description="The facility, or 'all' for a term of the whole loan.")
        ],
    ) -> list[LoanTerm]:
        """Every approved value that a term has had, oldest first."""
        return list(await loan_book.get_term_history(loan_id, facility_id, term_key))

    @server.tool(annotations=_READ_ONLY)
    async def get_terms(
        loan_id: LoanId,
        as_of: Annotated[dt.date, Field(description="The date to show the approved terms on.")],
        ctx: Context,
        includes_pending: Annotated[
            bool, Field(description="Also list what this job has proposed for any date.")
        ] = False,
    ) -> Terms:
        """The approved terms on a date, and what this job has proposed that waits for a person."""
        pending: list[PendingTerm] = []
        if includes_pending:
            person, job = caller(ctx), job_id(ctx)
            pending = [
                PendingTerm(document_id=change_set.document_id, **line.model_dump(include=_PENDING))
                for change_set in await loan_book.get_change_sets(loan_id)
                if change_set.job_id == job and change_set.proposed_by == person.subject
                for line in change_set.lines
                if line.status == "pending"
            ]
        return Terms(
            approved=tuple(await loan_book.get_terms(loan_id, as_of)), pending=tuple(pending)
        )

    @server.tool(annotations=_READ_ONLY)
    async def get_change_sets(
        loan_id: LoanId,
        status: Annotated[
            SetStatus | None, Field(description="Leave it out for every status.")
        ] = None,
    ) -> list[ChangeSet]:
        """What has been proposed for the loan and what was decided, in filing order."""
        return list(await loan_book.get_change_sets(loan_id, status=status))

    @server.tool(annotations=_SAFE_TO_REPEAT)
    @_explains_refusals
    async def propose_changes(
        loan_id: LoanId,
        document_id: DocumentId,
        lines: Annotated[list[ProposedLine], Field(description="One for each changed term.")],
        ctx: Context,
        facilities: Annotated[
            list[ProposedFacility],
            Field(description="Facilities that the filing adds and the loan doesn't have yet."),
        ] = [],  # noqa: B006 (pydantic copies it)
    ) -> ChangeSet:
        """Save changed terms in the draft for one filing. Nothing is written to the loan.

        The same line again changes nothing. Another value for the same term replaces the line.
        """
        return await loan_book.propose_changes(
            caller(ctx), job_id(ctx), loan_id, document_id, lines, facilities
        )

    @server.tool(annotations=_SAFE_TO_REPEAT)
    @_explains_refusals
    async def submit_change_set(
        loan_id: LoanId,
        document_id: DocumentId,
        ctx: Context,
        has_no_changes: Annotated[
            bool, Field(description="True if the filing changes none of the tracked terms.")
        ] = False,
    ) -> ChangeSet:
        """Send the draft for one filing to a person, or record that the filing changes nothing.

        The draft can't be changed after this.
        """
        return await loan_book.submit_change_set(
            caller(ctx), job_id(ctx), loan_id, document_id, has_no_changes=has_no_changes
        )

    @server.tool(annotations=_SAFE_TO_REPEAT)
    @_explains_refusals
    async def withdraw_change_set(
        loan_id: LoanId, document_id: DocumentId, ctx: Context
    ) -> ChangeSet:
        """Take back what this job proposed for one filing, to propose it again. Only works before
        a person has decided."""
        return await loan_book.withdraw_change_set(caller(ctx), job_id(ctx), loan_id, document_id)

    @server.tool(annotations=_SAFE_TO_REPEAT)
    @_explains_refusals
    async def decide_change_set(decision: Decision, ctx: Context) -> DecisionResult:
        """Approve or reject every line of a proposal. This writes the approved loan terms.

        For the person who decides, never for the agent.
        """
        return await loan_book.decide_change_set(caller(ctx), decision)

    return server


_PENDING = {"facility_id", "term_key", "new_value", "effective_from"}
