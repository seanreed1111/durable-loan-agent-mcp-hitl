"""The loan book server: reads terms, takes proposals, and writes what a person approves.

The rules are in ``loanbook/service.py``. The person comes from the request's token and the job from
its headers. Neither is an argument, so nothing the model writes can change them. The agent isn't
given ``decide_change_set``, ``renew_change_set`` or ``start_run``: see ``agent/options.py``.
"""

import datetime as dt
import functools
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, Any
from uuid import UUID

from mcp.server.auth.provider import TokenVerifier
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, ValidationError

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
from loan_desk.mcp_servers.filing_text import as_written, harmless, in_every_text
from loan_desk.mcp_servers.identity import EPOCH_HEADER, ScopedServer, caller, epoch_on, job_on
from loan_desk.ports import AuditLog, LoanBook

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


class RunStarted(BaseModel):
    model_config = ConfigDict(frozen=True)

    epoch: int


def shown[M: BaseModel](answer: M) -> M:
    """The answer with the texts in it made harmless: some are quotes from a filing."""
    return type(answer).model_validate(in_every_text(harmless, answer.model_dump(mode="json")))


def _as_written[M: (ProposedLine, ProposedFacility)](items: Sequence[M]) -> list[M]:
    """What the agent copied, with each &lt; turned back, in values and reasons as in quotes."""
    try:
        real = [
            type(item).model_validate(in_every_text(as_written, item.model_dump(mode="json")))
            for item in items
        ]
        for item in real:
            shown(item)  # what is saved has to fit when it is shown again
    except ValidationError as error:
        raise ToolError(
            "A text is too long with each < in it written as &lt;, or too short without that."
        ) from error
    return real


def refusal(refused: Refused) -> CallToolResult:
    """A refusal as a result the model can read, with the code for a program to act on."""
    return CallToolResult(
        content=[TextContent(type="text", text=harmless(f"Refused ({refused.code}): {refused}"))],
        structured_content={"refused": refused.code, "message": harmless(str(refused))},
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


def loan_book_server(
    loan_book: LoanBook, verifier: TokenVerifier, issuer: str, log: AuditLog
) -> ScopedServer:
    server = ScopedServer("loanbook", verifier=verifier, issuer=issuer, log=log)

    @server.tool(annotations=_READ_ONLY)
    async def list_term_definitions(loan_id: LoanId) -> TrackedTerms:
        """The terms to look for, the kind of value each one takes, and the loan's facilities."""
        return shown(await loan_book.get_tracked_terms(loan_id))

    @server.tool(annotations=_READ_ONLY)
    async def get_term_history(
        loan_id: LoanId,
        term_key: str,
        facility_id: Annotated[
            str, Field(description="The facility, or 'all' for a term of the whole loan.")
        ],
    ) -> list[LoanTerm]:
        """Every approved value that a term has had, oldest first."""
        history = await loan_book.get_term_history(loan_id, facility_id, term_key)
        return [shown(term) for term in history]

    @server.tool(annotations=_READ_ONLY)
    @_explains_refusals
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
            person, job = caller(), job_on(ctx, loan_id)
            pending = [
                PendingTerm(document_id=change_set.document_id, **line.model_dump(include=_PENDING))
                for change_set in await loan_book.get_change_sets(loan_id)
                if change_set.job_id == job and change_set.proposed_by == person.subject
                for line in change_set.lines
                if line.status == "pending"
            ]
        approved = tuple(await loan_book.get_terms(loan_id, as_of))
        return shown(Terms(approved=approved, pending=tuple(pending)))

    @server.tool(annotations=_READ_ONLY)
    async def get_change_sets(
        loan_id: LoanId,
        status: Annotated[
            SetStatus | None, Field(description="Leave it out for every status.")
        ] = None,
        document_id: Annotated[
            str | None, Field(description="One filing. Leave it out for all, which can be long.")
        ] = None,
    ) -> list[ChangeSet]:
        """What has been proposed for the loan and what was decided, in filing order."""
        return [
            shown(change_set)
            for change_set in await loan_book.get_change_sets(loan_id, status=status)
            if document_id in (None, change_set.document_id)
        ]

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

        The same line again changes nothing. Another value for the same term replaces the line. If
        part of an earlier proposal for the filing has to be done again, send only that part.
        """
        saved = await loan_book.propose_changes(
            caller(),
            job_on(ctx, loan_id),
            loan_id,
            document_id,
            _as_written(lines),
            _as_written(facilities),
            epoch=epoch_on(ctx),
        )
        return shown(saved)

    @server.tool(annotations=_SAFE_TO_REPEAT)
    @_explains_refusals
    async def submit_change_set(
        loan_id: LoanId,
        document_id: DocumentId,
        ctx: Context,
        has_no_changes: Annotated[
            bool,
            Field(
                description="True if the filing changes none of the tracked terms, or if you have "
                "nothing better to propose for what has to be done again."
            ),
        ] = False,
    ) -> ChangeSet:
        """Send the draft for one filing to a person, or record that the filing changes nothing.

        The draft can't be changed after this.
        """
        submitted = await loan_book.submit_change_set(
            caller(),
            job_on(ctx, loan_id),
            loan_id,
            document_id,
            has_no_changes=has_no_changes,
            epoch=epoch_on(ctx),
        )
        return shown(submitted)

    @server.tool(annotations=_SAFE_TO_REPEAT)
    @_explains_refusals
    async def withdraw_change_set(
        loan_id: LoanId, document_id: DocumentId, ctx: Context
    ) -> ChangeSet:
        """Take back what this job proposed for one filing, to propose it again.

        Only works before a person has decided, and before a later filing builds on it.
        """
        return shown(
            await loan_book.withdraw_change_set(
                caller(), job_on(ctx, loan_id), loan_id, document_id, epoch=epoch_on(ctx)
            )
        )

    @server.tool(annotations=_SAFE_TO_REPEAT)
    @_explains_refusals
    async def start_run(loan_id: LoanId, ctx: Context) -> RunStarted:
        """Say that a new run of a job begins. Calls from its earlier runs are refused from then on.

        For the worker, never for the agent. The job and the run are in the request's headers.
        """
        epoch = epoch_on(ctx)
        if not epoch:
            raise ToolError(f"This call doesn't say which run it is: {EPOCH_HEADER} is missing.")
        await loan_book.start_run(caller(), job_on(ctx, loan_id), loan_id, epoch)
        return RunStarted(epoch=epoch)

    @server.tool(annotations=_SAFE_TO_REPEAT)
    @_explains_refusals
    async def decide_change_set(decision: Decision) -> DecisionResult:
        """Approve or reject every line of a proposal. This writes the approved loan terms.

        For the person who decides, never for the agent.
        """
        return await loan_book.decide_change_set(caller(), decision)

    @server.tool(annotations=_SAFE_TO_REPEAT)
    @_explains_refusals
    async def renew_change_set(change_set_id: UUID) -> ChangeSet:
        """Give a proposal that nobody decided on in time a new deadline.

        For the person who decides, never for the agent.
        """
        return shown(await loan_book.renew_change_set(caller(), change_set_id))

    return server


_PENDING = {"facility_id", "term_key", "new_value", "effective_from"}
