"""Reads the audit log for a person: all calls of one job, or where one loan term comes from.

A term's trace is put together from two places. The loan book has the filing, the quote, the
proposal and the approver. The audit log has the calls that saved the proposal, sent it in and
approved it, with a hash of everything that was proposed. If the two don't agree, the trace says so.
"""

import datetime as dt
from collections.abc import AsyncGenerator, Generator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from typing import Any
from uuid import UUID

import psycopg
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.exc import DataError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from loan_desk.loanbook.models import ChangeLine, ChangeSet, Refused
from loan_desk.loanbook.service import load_change_set, payload_sha256
from loan_desk.loanbook.values import TermValue


class AuditProblem(Exception):
    """The audit log or the loan book isn't what it should be."""


class LoggedCall(BaseModel):
    """One row of the audit log."""

    model_config = ConfigDict(frozen=True)

    event_id: int
    at: dt.datetime
    actor_sub: str | None
    actor_name: str | None
    client_id: str | None
    server: str
    tool: str
    outcome: str
    job_id: UUID | None
    tool_use_id: str | None
    subject_ids: dict[str, Any]


class TermTrace(BaseModel):
    """One written value of a loan term, and how it got there."""

    model_config = ConfigDict(frozen=True)

    term_version_id: int
    loan_id: str
    facility_id: str
    facility_name: str
    term_key: str
    term_label: str
    value: TermValue
    starts: dt.date
    ends: dt.date | None
    next_starts: dt.date | None  # the next value of the same term
    approved_by: str
    approved_by_name: str
    approved_at: dt.datetime

    document_title: str | None  # None if the filing isn't in the database any more
    line: ChangeLine  # what was proposed, as the loan book has it now
    proposal: ChangeSet

    calls: tuple[LoggedCall, ...]  # about the proposal, and oldest first

    @property
    def approval(self) -> LoggedCall | None:
        """The call that wrote this value, by the person that the loan book names."""
        for call in self.calls:
            if (call.tool, call.actor_sub) == ("decide_change_set", self.approved_by) and (
                self._in(call) is not None
            ):
                return call
        return None

    def _in(self, call: LoggedCall) -> Mapping[str, Any] | None:
        """What the row says about this value, if it was written by that call."""
        written = {
            "change_id": str(self.line.change_id),
            "status": "applied",
            "term_version_id": self.term_version_id,
        }
        lines = call.subject_ids.get("lines")
        for line in lines if isinstance(lines, list) else []:
            if isinstance(line, Mapping) and written.items() <= line.items():
                return line
        return None

    @property
    def submission(self) -> LoggedCall | None:
        """The call that sent the proposal in, for the person that the loan book names."""
        for call in self.calls:
            if (call.tool, call.actor_sub) == ("submit_change_set", self.proposal.proposed_by):
                return call
        return None

    @property
    def is_from_before_hashes(self) -> bool:
        """Phase 11 began to log a hash of the proposal. A row from before can't have one."""
        return any(
            call is not None and "payload_sha256" not in call.subject_ids
            for call in (self.submission, self.approval)
        )

    @property
    def problems(self) -> tuple[str, ...]:
        """Everything that doesn't fit together. What is in the log can't be changed without a
        trace, so what differs from it was changed in the loan book, by somebody who didn't go
        through its server."""
        found: list[str] = []
        if self.submission is None:
            found.append(
                f"The audit log has no row in which {self.proposal.proposed_by_name}'s job sent "
                "this proposal in."
            )
        if self.approval is None:
            found.append(
                f"The audit log has no row in which {self.approved_by_name} approved this value."
            )
        logged = self._in(self.approval) or {} if self.approval else {}
        said = self.approval.subject_ids if self.approval else {}
        approved_at = self.approved_at.astimezone(dt.UTC).isoformat()
        starts = self.line.effective_from or self.line.decided_effective_from
        if self.value != self.line.new_value:
            found.append("The value isn't the one that was proposed and approved.")
        if (self.loan_id, self.facility_id, self.term_key) != (
            self.proposal.loan_id,
            self.line.facility_id,
            self.line.term_key,
        ):
            found.append("The proposal was for another loan, facility or term.")
        if (self.facility_name, self.term_label) != (
            self.line.facility_name,
            self.line.term_label,
        ):
            found.append("The facility or the term had another name in the proposal.")
        if self.starts != starts or logged.get("starts", str(starts)) != str(starts):
            found.append("The first day isn't the one that was approved.")
        if self.ends != self.next_starts:
            found.append("The last day doesn't fit the next value of this term.")
        if self.approval and (
            self.approved_by_name != self.approval.actor_name
            or said.get("decided_at", approved_at) != approved_at
        ):
            found.append("The approver's name or the time isn't the one in the audit log.")
        now = payload_sha256(self.proposal)
        for call in (self.submission, self.approval):
            if call and (
                call.subject_ids.get("payload_sha256", now) != now
                or call.job_id != self.proposal.job_id
            ):
                found.append("The proposal isn't what it was when it was sent in and approved.")
                break
        return tuple(found)


@asynccontextmanager
async def reading(engine: AsyncEngine) -> AsyncGenerator[AsyncConnection]:
    """A look at the database as it is at one moment. It can't change anything."""
    async with engine.connect() as conn:
        for statement in (
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
            "SET LOCAL transaction_timeout = 0",  # a long log takes its time
            "SET LOCAL TimeZone = 'UTC'",  # which the times in the hashes are in
        ):
            await conn.execute(text(statement))
        yield conn


@contextmanager
def _making_sense_of(what: str) -> Generator[None]:
    """Somebody who can write to the database can also write what nobody can read."""
    try:
        yield
    except (ValueError, DataError, psycopg.DataError, RecursionError) as error:
        raise AuditProblem(
            f"{what} can't be read, so something there wasn't written by the two servers "
            f"({type(error).__name__}). `desk audit verify` may say where."
        ) from error


_CALLS = """
SELECT event_id, at, actor_sub, actor_name, client_id, server, tool, outcome, job_id, tool_use_id,
       subject_ids
FROM audit.events
"""


def _calls(rows: Sequence[Mapping[str, Any]]) -> tuple[LoggedCall, ...]:
    return tuple(LoggedCall.model_validate(dict(row)) for row in rows)


async def calls_of_job(engine: AsyncEngine, job_id: UUID) -> Sequence[LoggedCall]:
    """Every call that was made for a job, its decisions included, oldest first."""
    async with reading(engine) as conn:
        with _making_sense_of(f"The log of job {job_id}"):
            rows = await conn.execute(
                text(f"{_CALLS} WHERE job_id = :job_id ORDER BY event_id"), {"job_id": job_id}
            )
            return _calls(rows.mappings().all())


async def trace_term(engine: AsyncEngine, term_version_id: int) -> TermTrace:
    async with reading(engine) as conn:
        with _making_sense_of(f"Term version {term_version_id}, or what the log has about it,"):
            return await _trace_term(conn, term_version_id)


async def _trace_term(conn: AsyncConnection, term_version_id: int) -> TermTrace:
    rows = await conn.execute(
        text(
            """
            SELECT v.term_version_id, v.loan_id, v.facility_id, f.name AS facility_name,
                   v.term_key, d.label AS term_label, v.value, lower(v.valid) AS starts,
                   upper(v.valid) AS ends, v.approved_by, v.approved_by_name, v.approved_at,
                   (SELECT min(lower(n.valid)) FROM loanbook.term_versions n
                    WHERE (n.loan_id, n.facility_id, n.term_key)
                          = (v.loan_id, v.facility_id, v.term_key)
                      AND lower(n.valid) > lower(v.valid)) AS next_starts,
                   doc.title AS document_title, v.change_id, c.change_set_id
            FROM loanbook.term_versions v
            JOIN loanbook.facilities f USING (loan_id, facility_id)
            JOIN loanbook.term_definitions d USING (term_key)
            JOIN loanbook.proposed_changes c USING (change_id)
            JOIN loanbook.change_sets s USING (change_set_id)
            LEFT JOIN filings.documents doc
              ON doc.loan_id = s.loan_id AND doc.document_id = s.document_id
            WHERE v.term_version_id = :id
            """
        ),
        {"id": term_version_id},
    )
    term = rows.mappings().one_or_none()
    if term is None:
        raise Refused(
            "not_found",
            f"There is no term version {term_version_id}. `desk loan terms` shows their numbers.",
        )
    # The time only says whether a proposal that still waits has run out. This one is decided.
    proposal = await load_change_set(conn, term["change_set_id"], term["approved_at"])
    rows = await conn.execute(
        text(
            f"""
            {_CALLS}
            WHERE outcome = 'ok' AND subject_ids @> jsonb_build_object(
              'change_set_id', CAST(:change_set_id AS text))
            ORDER BY event_id
            """
        ),
        {"change_set_id": str(proposal.change_set_id)},
    )
    return TermTrace.model_validate(
        {
            **term,
            "proposal": proposal,
            "line": next(x for x in proposal.lines if x.change_id == term["change_id"]),
            "calls": _calls(rows.mappings().all()),
        }
    )
