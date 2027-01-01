"""The loan book on Postgres: the only code that writes a loan term.

Each public method that writes is one transaction, audit row included, and takes a lock on the
loan first, so two calls for the same loan never interleave. A refusal undoes everything and then
leaves an audit row of its own. The SQL is written out so that every rule can be read here.

What a decision has to pass, in this order: it isn't a repeated one, the proposal is pending and
hadn't run out when the decision was stored, it is the one that the approver saw, no part of it is
out of date, somebody else proposed it, every earlier filing is settled, every line has a complete
answer, and each approved line still builds on the current term.

When something changes, every undecided line of the loan is looked at again. One that no longer
builds on the newest value before it becomes *stale*, and its filing has to be done again. So does
one with a rejected line, up to twice. ``rules.py`` says when a filing is settled.
"""

import datetime as dt
import hashlib
import json
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from anyio import CancelScope
from pydantic import BaseModel
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from loan_desk.audit.log import Event, Outcome, append, current_call, fingerprint
from loan_desk.clock import EASTERN
from loan_desk.filings.quotes import find_quote
from loan_desk.loanbook import redo, rules
from loan_desk.loanbook.models import (
    CONDITIONS_NOT_MET,
    WHOLE_LOAN,
    Actor,
    ChangeLine,
    ChangeSet,
    Decision,
    DecisionResult,
    Facility,
    LineDecision,
    LineStatus,
    Loan,
    LoanTerm,
    ProposedFacility,
    ProposedLine,
    Refused,
    SetStatus,
    TermDefinition,
    TrackedTerms,
)
from loan_desk.loanbook.values import TermValue
from loan_desk.ports import Clock, Filing, FilingStore, Section
from loan_desk.printable import looks_of

APPROVAL_TTL = dt.timedelta(hours=72)  # how long a proposal waits for a decision


def sha256_of(data: object) -> str:
    """Hash of the data as canonical JSON, so the same content always gives the same hash."""
    if isinstance(data, BaseModel):
        data = data.model_dump(mode="json")
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def payload_sha256(change_set: ChangeSet) -> str:
    """Hash of everything that was proposed. Leaves out what can change while it waits."""
    moving = {
        "status",
        "reject_reason",
        "decided_effective_from",
        "old_value_status",
        "new_facility_quote",
    }
    of_the_set = (
        *("status", "redo_status", "rework_no", "expires_at", "held_up_by"),
        *("decided_by_name", "decided_at", "left_out"),
    )
    return sha256_of(
        change_set.model_dump(
            mode="json",
            exclude={
                **dict.fromkeys((*of_the_set, "payload_sha256"), True),
                "lines": {"__all__": moving},
            },
        )
    )


def decision_sha256_of(decision: Decision) -> str:
    """The same for the same decision, whenever it is sent."""
    lines = sorted(decision.lines, key=lambda line: line.change_id)
    sent = decision.model_copy(update={"lines": tuple(lines)})
    return sha256_of(sent.model_dump(mode="json", exclude={"stored_at"}))


def _value_json(value: TermValue) -> str:
    return value.model_dump_json()


_WRITTEN_TERMS = """
SELECT v.term_version_id, v.facility_id, f.name AS facility_name, v.term_key,
       d.label AS term_label, v.value,
       lower(v.valid) AS starts, upper(v.valid) AS ends,
       s.document_id, c.source_section, c.source_quote, c.quotes_deleted_text,
       v.approved_by_name, v.approved_by NOT LIKE 'typed:%' AS approver_signed_in, v.approved_at
FROM loanbook.term_versions v
JOIN loanbook.facilities f USING (loan_id, facility_id)
JOIN loanbook.term_definitions d USING (term_key)
JOIN loanbook.proposed_changes c USING (change_id)
JOIN loanbook.change_sets s USING (change_set_id)
"""


@dataclass
class _Call:
    """One call to the loan book, as the audit log will record it."""

    actor: Actor
    tool: str
    arguments: object
    ids: dict[str, Any]
    job_id: UUID | None = None
    left_out: redo.TooLate | None = None  # kept, although the call is refused
    is_logged: bool = False


@dataclass(frozen=True)
class _Written:
    """The newest written version of a term."""

    term_version_id: int
    change_id: UUID
    starts: dt.date
    document_order: int
    value_kind: str


@dataclass(frozen=True)
class _Base:
    """What a proposed line builds on: a written version, or a pending line of the same job."""

    term_version_id: int | None = None
    change_id: UUID | None = None
    starts: dt.date | None = None  # unknown while the line it builds on is conditional
    value_kind: str = "removed"  # nothing to build on is the same as a removed value


class PostgresLoanBook:
    def __init__(
        self,
        engine: AsyncEngine,
        filings: FilingStore,
        clock: Clock,
        *,
        allows_self_approval: bool = False,
        approval_ttl: dt.timedelta = APPROVAL_TTL,
    ) -> None:
        self._engine = engine
        self._filings = filings
        self._clock = clock
        self._allows_self_approval = allows_self_approval
        self._approval_ttl = approval_ttl

    # --- Reading ------------------------------------------------------------------------

    async def list_loans(self) -> Sequence[Loan]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                text("SELECT loan_id, borrower, title FROM loanbook.loans ORDER BY loan_id")
            )
            return [Loan.model_validate(dict(row)) for row in rows.mappings()]

    async def get_change_sets(
        self, loan_id: str, *, status: SetStatus | None = None
    ) -> Sequence[ChangeSet]:
        filings = await self._filings.list_filings(loan_id)
        async with self._engine.connect() as conn:
            ids = await conn.scalars(
                text(
                    """
                    SELECT change_set_id FROM loanbook.change_sets
                    WHERE loan_id = :loan_id ORDER BY document_order, change_set_id
                    """
                ),
                {"loan_id": loan_id},
            )
            found = [await self._load(conn, change_set_id) for change_set_id in ids.all()]
        settled = rules.settled_filings(found)
        return [
            change_set.model_copy(
                update={"held_up_by": redo.held_up_by(change_set, filings, settled)}
            )
            if rules.is_undecided(change_set)
            else change_set
            for change_set in found
            if status in (None, change_set.status)
        ]

    async def get_terms(self, loan_id: str, as_of: dt.date) -> Sequence[LoanTerm]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                text(
                    f"""
                    {_WRITTEN_TERMS}
                    WHERE v.loan_id = :loan_id
                      AND v.valid @> CAST(:as_of AS date)
                      AND v.value ->> 'kind' <> 'removed'
                    ORDER BY v.facility_id = 'all', f.name, d.label
                    """
                ),
                {"loan_id": loan_id, "as_of": as_of},
            )
            return [LoanTerm.model_validate(dict(row)) for row in rows.mappings()]

    async def get_term_history(
        self, loan_id: str, facility_id: str, term_key: str
    ) -> Sequence[LoanTerm]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                text(
                    f"""
                    {_WRITTEN_TERMS}
                    WHERE v.loan_id = :loan_id AND v.facility_id = :facility_id
                      AND v.term_key = :term_key
                    ORDER BY lower(v.valid)
                    """
                ),
                {"loan_id": loan_id, "facility_id": facility_id, "term_key": term_key},
            )
            return [LoanTerm.model_validate(dict(row)) for row in rows.mappings()]

    async def get_tracked_terms(self, loan_id: str) -> TrackedTerms:
        async with self._engine.connect() as conn:
            terms = await conn.execute(
                text(
                    """
                    SELECT term_key, label, value_kind, is_per_facility
                    FROM loanbook.term_definitions ORDER BY term_key
                    """
                )
            )
            facilities = await conn.execute(
                text(
                    """
                    SELECT facility_id, name FROM loanbook.facilities
                    WHERE loan_id = :loan_id ORDER BY facility_id
                    """
                ),
                {"loan_id": loan_id},
            )
            return TrackedTerms(
                terms=tuple(TermDefinition.model_validate(dict(row)) for row in terms.mappings()),
                facilities=tuple(
                    Facility.model_validate(dict(row)) for row in facilities.mappings()
                ),
            )

    # --- Proposing ----------------------------------------------------------------------

    async def start_run(self, actor: Actor, job_id: UUID, loan_id: str, epoch: int) -> None:
        """A worker says that its run of the job begins, before it starts the agent."""
        ids = {"loan_id": loan_id, "epoch": epoch}
        call = _Call(actor, "start_run", ids, dict(ids), job_id)
        async with self._transaction(call) as conn:
            await _lock_loan(conn, loan_id)
            await _check_is_newest_run(conn, actor, job_id, epoch)
            is_new = await conn.scalar(
                text(
                    """
                    INSERT INTO loanbook.job_epochs AS known (job_id, started_by, epoch)
                    VALUES (:job_id, :subject, :epoch)
                    ON CONFLICT (job_id, started_by) DO UPDATE SET epoch = excluded.epoch
                      WHERE known.epoch < excluded.epoch
                    RETURNING true
                    """
                ),
                {"job_id": job_id, "subject": actor.subject, "epoch": epoch},
            )
            if is_new:
                await _audit(conn, call, "ok")

    async def propose_changes(
        self,
        actor: Actor,
        job_id: UUID,
        loan_id: str,
        document_id: str,
        lines: Sequence[ProposedLine],
        facilities: Sequence[ProposedFacility] = (),
        *,
        epoch: int = 0,
    ) -> ChangeSet:
        arguments = {
            "loan_id": loan_id,
            "document_id": document_id,
            "lines": [line.model_dump(mode="json") for line in lines],
            "facilities": [facility.model_dump(mode="json") for facility in facilities],
        }
        call = _Call(
            actor,
            "propose_changes",
            arguments,
            {"loan_id": loan_id, "document_id": document_id},
            job_id,
        )
        async with self._transaction(call) as conn:
            if not lines:
                raise Refused("no_lines", "Send at least one changed term.")
            filing = await self._find_filing(loan_id, document_id)
            await _lock_loan(conn, loan_id)
            await _check_is_newest_run(conn, actor, job_id, epoch)
            await _check_job_has_one_loan(conn, actor, job_id, loan_id)

            existing = await self._find(conn, actor, job_id, loan_id, document_id)
            if existing is not None:
                call.ids["change_set_id"] = str(existing.change_set_id)
            is_closed = existing is not None and existing.status != "draft"
            if existing is not None and is_closed and not rules.needs_redo(existing):
                if _is_already_in(existing, lines, facilities):
                    return existing
                raise Refused(
                    "already_submitted",
                    f"The proposal for {document_id} was submitted and can't change any more.",
                )
            await redo.check_is_open(conn, actor, job_id, loan_id, document_id)
            await redo.check_not_rejected_for_good(conn, loan_id, document_id, lines)

            if existing is not None and existing.status == "draft":
                change_set_id = existing.change_set_id
            elif existing is not None and existing.status != "decided":
                change_set_id = await _replace(conn, actor, job_id, loan_id, filing, existing)
            else:
                change_set_id = await _insert_change_set(
                    conn, actor, job_id, loan_id, filing, "draft"
                )
            if facilities:
                sections = await self._filings.list_sections(loan_id, document_id)
                for facility in facilities:
                    await _save_facility(conn, loan_id, change_set_id, facility, sections)
            for line in lines:
                section = await self._filings.read_section(
                    loan_id, document_id, line.source_section
                )
                try:
                    await _save_line(
                        conn, actor, job_id, loan_id, filing, change_set_id, line, section
                    )
                except Refused as refused:
                    if refused.code == "out_of_order":
                        call.left_out = redo.TooLate(
                            actor, job_id, loan_id, document_id, line, str(refused)
                        )
                    raise

            saved = await self._load(conn, change_set_id)
            if saved != existing:  # a repeat changes nothing, so there is nothing to log
                call.ids["change_set_id"] = str(change_set_id)
                call.ids["change_ids"] = [str(line.change_id) for line in saved.lines]
                await _audit(conn, call, "ok")
            return saved

    async def submit_change_set(
        self,
        actor: Actor,
        job_id: UUID,
        loan_id: str,
        document_id: str,
        *,
        has_no_changes: bool = False,
        epoch: int = 0,
    ) -> ChangeSet:
        arguments = {
            "loan_id": loan_id,
            "document_id": document_id,
            "has_no_changes": has_no_changes,
        }
        call = _Call(
            actor,
            "submit_change_set",
            arguments,
            {"loan_id": loan_id, "document_id": document_id},
            job_id,
        )
        async with self._transaction(call) as conn:
            filing = await self._find_filing(loan_id, document_id)
            await _lock_loan(conn, loan_id)
            await _check_is_newest_run(conn, actor, job_id, epoch)
            await _check_job_has_one_loan(conn, actor, job_id, loan_id)
            existing = await self._find(conn, actor, job_id, loan_id, document_id)
            is_redo = existing is not None and rules.needs_redo(existing)
            if existing is not None:
                call.ids["change_set_id"] = str(existing.change_set_id)

            if has_no_changes:
                if existing is not None and existing.status == "no_changes":
                    return existing
                if existing is not None and not is_redo:
                    raise Refused(
                        "has_lines",
                        f"There are already proposed changes for {document_id}. If they are wrong, "
                        "take them back with withdraw_change_set first.",
                    )
                await redo.check_is_open(conn, actor, job_id, loan_id, document_id)
                change_set_id = await self._give_up_the_rest(
                    conn, actor, job_id, loan_id, filing, existing
                )
            else:
                if is_redo:
                    raise Refused(
                        "needs_redo",
                        f"Part of the proposal for {document_id} has to be proposed again. Do that "
                        "first, or set has_no_changes to true if there is nothing to propose.",
                    )
                if existing is None:
                    raise Refused("no_lines", f"Nothing was proposed for {document_id} yet.")
                if existing.status == "no_changes":
                    raise Refused(
                        "already_submitted", f"{document_id} was recorded as changing nothing."
                    )
                if existing.status != "draft":
                    return existing
                await redo.check_is_open(conn, actor, job_id, loan_id, document_id)
                change_set_id = await self._submit_what_can_be(
                    conn, actor, job_id, loan_id, filing, existing
                )

            call.ids["change_set_id"] = str(change_set_id)
            call.ids["stale"] = [
                str(change_id) for change_id in await redo.mark_stale(conn, loan_id)
            ]
            submitted = await self._load(conn, change_set_id)
            if submitted.payload_sha256:
                call.ids["payload_sha256"] = submitted.payload_sha256
            await _audit(conn, call, "ok")
            return submitted

    async def _give_up_the_rest(
        self,
        conn: AsyncConnection,
        actor: Actor,
        job_id: UUID,
        loan_id: str,
        filing: Filing,
        existing: ChangeSet | None,
    ) -> UUID:
        """The filing changes nothing, or nothing more than what is fine already."""
        if existing is not None and rules.is_undecided(existing):
            change_set_id = await _replace(conn, actor, job_id, loan_id, filing, existing)
            kept = await self._load(conn, change_set_id)
            return await self._submit_what_can_be(conn, actor, job_id, loan_id, filing, kept)
        change_set_id = await _insert_change_set(conn, actor, job_id, loan_id, filing, "no_changes")
        await redo.close_redos(conn, change_set_id)
        return change_set_id

    async def _submit_what_can_be(
        self,
        conn: AsyncConnection,
        actor: Actor,
        job_id: UUID,
        loan_id: str,
        filing: Filing,
        draft: ChangeSet,
    ) -> UUID:
        """A person can have decided on something since a line was saved, so that the line would
        come too late now. It is out of date then, and the others go on without it."""
        change_set_id, lines = draft.change_set_id, draft.lines
        too_late: list[UUID] = []
        for line in lines:
            try:
                await _refresh_base(conn, actor, job_id, loan_id, filing, change_set_id, line)
            except Refused as refused:
                if refused.code not in ("already_written", "nothing_to_remove", "out_of_order"):
                    raise
                too_late.append(line.change_id)
                if refused.code != "already_written":
                    missed = redo.TooLate(
                        actor, job_id, loan_id, filing.document_id, line, str(refused)
                    )
                    await redo.note_left_out(conn, missed)
        if too_late:
            await redo.set_stale(conn, too_late)
            change_set_id = await _replace(conn, actor, job_id, loan_id, filing, draft)
            lines = (await self._load(conn, change_set_id)).lines
        if not lines:
            await _set_status(conn, change_set_id, "no_changes")
            await redo.close_redos(conn, change_set_id)
            return change_set_id
        await self._freeze(conn, change_set_id)
        return change_set_id

    async def _freeze(self, conn: AsyncConnection, change_set_id: UUID) -> None:
        """From then on a person can decide on it, and it can't change any more."""
        fresh = await self._load(conn, change_set_id)
        await conn.execute(
            text(
                """
                UPDATE loanbook.change_sets
                SET status = 'pending', payload_sha256 = :payload_sha256, expires_at = :expires_at
                WHERE change_set_id = :change_set_id
                """
            ),
            {
                "change_set_id": change_set_id,
                "payload_sha256": payload_sha256(fresh),
                "expires_at": self._clock.now() + self._approval_ttl,
            },
        )

    async def withdraw_change_set(
        self, actor: Actor, job_id: UUID, loan_id: str, document_id: str, *, epoch: int = 0
    ) -> ChangeSet:
        ids = {"loan_id": loan_id, "document_id": document_id}
        call = _Call(actor, "withdraw_change_set", ids, dict(ids), job_id)
        async with self._transaction(call) as conn:
            await self._find_filing(loan_id, document_id)
            await _lock_loan(conn, loan_id)
            await _check_is_newest_run(conn, actor, job_id, epoch)
            existing = await self._find(
                conn, actor, job_id, loan_id, document_id, includes_withdrawn=True
            )
            if existing is None:
                raise Refused("no_lines", f"Nothing was proposed for {document_id} yet.")
            if existing.status == "withdrawn":
                return existing
            call.ids["change_set_id"] = str(existing.change_set_id)
            if existing.status not in ("draft", "pending", "expired"):
                raise Refused(
                    "not_pending",
                    f"The proposal for {document_id} is {existing.status}, so it can't be "
                    "withdrawn.",
                )
            # One that another job has settled meanwhile can't be written anyway.
            is_settled = document_id in await redo.settled_filings(conn, loan_id)
            later = await redo.find_what_builds_on(conn, existing.change_set_id)
            if later and not is_settled:
                raise Refused(
                    "is_built_on",
                    f"The proposal for {', '.join(later)} builds on the one for {document_id}. "
                    f"Withdraw {later[0]} first, and propose both again.",
                )
            await redo.withdraw(conn, existing.change_set_id)
            call.ids["stale"] = [
                str(change_id) for change_id in await redo.mark_stale(conn, loan_id)
            ]
            await _audit(conn, call, "ok")
            return await self._load(conn, existing.change_set_id)

    # --- Deciding -----------------------------------------------------------------------

    async def decide_change_set(self, actor: Actor, decision: Decision) -> DecisionResult:
        decision_sha256 = decision_sha256_of(decision)
        call = _Call(
            actor,
            "decide_change_set",
            decision.model_dump(mode="json"),
            {"change_set_id": str(decision.change_set_id)},
        )
        async with self._transaction(call) as conn:
            change_set = await self._lock_by_id(conn, call, decision.change_set_id)
            loan_id = change_set.loan_id

            if change_set.status == "decided":
                await _check_is_a_repeat(conn, actor, change_set, decision_sha256)
                return await self._result(conn, change_set)
            self._check_may_decide(actor, change_set, decision)
            await self._check_its_turn(conn, change_set)
            answers = _check_every_line_is_answered(change_set, decision)
            _check_no_date_is_ahead(change_set, answers, self._clock.now())

            # Work everything out first. A refusal here leaves every line as it was.
            outcomes = {
                line.change_id: await _judge(conn, loan_id, line, answers[line.change_id])
                for line in change_set.lines
            }

            now = self._clock.now()
            versions: dict[UUID, int] = {}
            starts: dict[UUID, dt.date] = {}
            for line in change_set.lines:
                answer = answers[line.change_id]
                if start := answer.effective_from or line.effective_from:
                    starts[line.change_id] = start
                if outcomes[line.change_id] == "applied":
                    versions[line.change_id] = await _write_version(
                        conn, actor, now, change_set, line, answer
                    )
                await conn.execute(
                    text(
                        """
                        UPDATE loanbook.proposed_changes
                        SET status = :status, reject_reason = :reject_reason,
                            decided_effective_from = :decided_effective_from
                        WHERE change_id = :change_id
                        """
                    ),
                    {
                        "change_id": line.change_id,
                        "status": outcomes[line.change_id],
                        "reject_reason": answer.reject_reason or None,
                        "decided_effective_from": answer.effective_from,
                    },
                )
            await conn.execute(
                text(
                    """
                    UPDATE loanbook.change_sets
                    SET status = 'decided', redo_status = :redo_status, decided_by = :subject,
                        decided_by_name = :name, decided_at = :now,
                        decision_sha256 = :decision_sha256
                    WHERE change_set_id = :change_set_id
                    """
                ),
                {
                    "change_set_id": change_set.change_set_id,
                    "redo_status": redo.redo_after(change_set, answers, outcomes),
                    "subject": actor.subject,
                    "name": actor.name,
                    "now": now,
                    "decision_sha256": decision_sha256,
                },
            )
            call.ids["lines"] = [
                {
                    "change_id": str(change_id),
                    "status": status,
                    "term_version_id": versions.get(change_id),
                    "starts": starts[change_id].isoformat() if change_id in versions else None,
                }
                for change_id, status in outcomes.items()
            ]
            # With these, a trace can tell whether the proposal or the term was changed since.
            call.ids["payload_sha256"] = payload_sha256(change_set)
            call.ids["decided_at"] = now.astimezone(dt.UTC).isoformat()
            await redo.close_redos(conn, change_set.change_set_id)
            call.ids["stale"] = [
                str(change_id) for change_id in await redo.mark_stale(conn, loan_id)
            ]
            await _audit(conn, call, "ok")
            return await self._result(conn, change_set)

    async def renew_change_set(self, actor: Actor, change_set_id: UUID) -> ChangeSet:
        ids = {"change_set_id": str(change_set_id)}
        call = _Call(actor, "renew_change_set", ids, dict(ids))
        async with self._transaction(call) as conn:
            change_set = await self._lock_by_id(conn, call, change_set_id)
            if change_set.status == "pending":
                return change_set
            if change_set.status != "expired":
                raise Refused("not_pending", f"This proposal is {change_set.status}, not expired.")
            if rules.needs_redo(change_set):
                raise Refused(
                    "needs_redo", "Part of this is out of date, so the agent has to do it again."
                )
            if change_set.document_id in await redo.settled_filings(conn, change_set.loan_id):
                raise redo.settled_already(change_set.document_id)
            await conn.execute(
                text(
                    "UPDATE loanbook.change_sets SET expires_at = :expires_at "
                    "WHERE change_set_id = :change_set_id"
                ),
                {
                    "change_set_id": change_set_id,
                    "expires_at": self._clock.now() + self._approval_ttl,
                },
            )
            await _audit(conn, call, "ok")
            return await self._load(conn, change_set_id)

    async def _lock_by_id(
        self, conn: AsyncConnection, call: _Call, change_set_id: UUID
    ) -> ChangeSet:
        """The proposal, with its loan locked. Adds to ``call`` what the audit log should say."""
        rows = await conn.execute(
            text("SELECT loan_id, job_id FROM loanbook.change_sets WHERE change_set_id = :id"),
            {"id": change_set_id},
        )
        found = rows.mappings().one_or_none()
        if found is None:
            raise Refused("not_found", "There is no such proposal.")
        call.job_id = found["job_id"]
        call.ids["loan_id"] = found["loan_id"]
        await _lock_loan(conn, found["loan_id"])
        change_set = await self._load(conn, change_set_id)
        call.ids["document_id"] = change_set.document_id
        return change_set

    def _check_may_decide(self, actor: Actor, change_set: ChangeSet, decision: Decision) -> None:
        if not rules.is_undecided(change_set):
            raise Refused("not_pending", f"This proposal is {change_set.status}, not pending.")
        # Not later than now, whatever the caller says. Earlier is the caller's word, and somebody
        # who may approve could renew the proposal just as well.
        stored_at = min(decision.stored_at or self._clock.now(), self._clock.now())
        assert change_set.expires_at is not None
        if stored_at >= change_set.expires_at:
            raise Refused(
                "expired",
                "Nobody decided on this proposal in time. Renew it first, and look at it again.",
            )
        if decision.payload_sha256 != change_set.payload_sha256:
            raise Refused("payload_changed", "The proposal isn't the one you were shown.")
        if any(line.status == "stale" for line in change_set.lines):
            raise Refused("needs_redo", "An earlier decision made part of this out of date.")
        approves = any(line.is_approved for line in decision.lines)
        if approves and change_set.proposed_by.startswith("typed:"):
            raise Refused(
                "self_approval",
                f"{change_set.proposed_by_name} only typed that name, before people had to sign "
                "in, so it could have been you. This proposal can only be rejected.",
            )
        if change_set.proposed_by == actor.subject and not self._allows_self_approval:
            raise Refused(
                "self_approval",
                f"{actor.name} started the job that proposed this, so someone else has to decide.",
            )

    async def _check_its_turn(self, conn: AsyncConnection, change_set: ChangeSet) -> None:
        """Oldest filing first. A later one that is approved too early would keep the earlier one
        out for good, because a term can't be changed backwards."""
        settled = await redo.settled_filings(conn, change_set.loan_id)
        if change_set.document_id in settled:
            raise redo.settled_already(change_set.document_id)
        filings = await self._filings.list_filings(change_set.loan_id)
        if earlier := redo.held_up_by(change_set, filings, settled):
            raise Refused(
                "earlier_filing_open",
                f"Filings are decided oldest first, and {earlier[0]} isn't settled yet.",
            )

    async def _result(self, conn: AsyncConnection, change_set: ChangeSet) -> DecisionResult:
        """What was decided, and where that leaves the job now."""
        ids = await conn.scalars(
            text(
                """
                SELECT change_set_id FROM loanbook.change_sets
                WHERE proposed_by = :proposed_by AND job_id = :job_id AND loan_id = :loan_id
                ORDER BY document_order, revision
                """
            ),
            change_set.model_dump(include={"proposed_by", "job_id", "loan_id"}),
        )
        of_the_job = rules.latest([await self._load(conn, each) for each in ids.all()])
        return DecisionResult.model_validate(
            {
                **await _load_result(conn, change_set.change_set_id),
                "filings_to_redo": [s.document_id for s in of_the_job if rules.needs_redo(s)],
                "filings_undecided": [
                    s.document_id
                    for s in of_the_job
                    if rules.is_undecided(s) and not rules.needs_redo(s)
                ],
            }
        )

    # --- Shared steps -------------------------------------------------------------------

    async def _load(self, conn: AsyncConnection, change_set_id: UUID) -> ChangeSet:
        return await load_change_set(conn, change_set_id, self._clock.now())

    async def _find(
        self,
        conn: AsyncConnection,
        actor: Actor,
        job_id: UUID,
        loan_id: str,
        document_id: str,
        *,
        includes_withdrawn: bool = False,
    ) -> ChangeSet | None:
        """This person's newest set for the filing in this job. Nobody else's can be reached."""
        change_set_id = await _find_change_set(
            conn, actor, job_id, loan_id, document_id, includes_withdrawn=includes_withdrawn
        )
        return None if change_set_id is None else await self._load(conn, change_set_id)

    async def _find_filing(self, loan_id: str, document_id: str) -> Filing:
        for filing in await self._filings.list_filings(loan_id):
            if filing.document_id == document_id:
                return filing
        raise Refused("not_found", f"Loan {loan_id} has no filing {document_id}.")

    @asynccontextmanager
    async def _transaction(self, call: _Call) -> AsyncGenerator[AsyncConnection]:
        """One transaction. If the call is refused, undo it all, then log the refusal."""
        # If the caller hangs up, the server stops waiting for this. It mustn't do so between the
        # end of a transaction and the word that there is a row, or it would write another one.
        try:
            async with self._engine.connect() as conn:
                await conn.begin()
                yield conn
                with CancelScope(shield=True):
                    await conn.commit()
                    _tell_the_server(call)
        except Refused as refused:
            call.ids["refusal"] = refused.code
            with CancelScope(shield=True):
                async with self._engine.begin() as conn:
                    if call.left_out is not None:
                        await redo.note_left_out(conn, call.left_out)
                    await _audit(conn, call, "refused")
                _tell_the_server(call)
            raise


async def _lock_loan(conn: AsyncConnection, loan_id: str) -> None:
    """Held until the transaction ends. An advisory lock needs no right to change the loan."""
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('loan ' || :loan_id, 0))"),
        {"loan_id": loan_id},
    )
    found = await conn.scalar(
        text("SELECT EXISTS (SELECT FROM loanbook.loans WHERE loan_id = :loan_id)"),
        {"loan_id": loan_id},
    )
    if not found:
        raise Refused("not_found", f"The loan book has no {loan_id}. `desk loan seed` adds a loan.")


async def _check_is_newest_run(
    conn: AsyncConnection, actor: Actor, job_id: UUID, epoch: int
) -> None:
    """A worker that was only paused, or an agent that outlived its worker, could otherwise go on
    beside the run that replaced it. The lock on the loan is held already."""
    newest = await conn.scalar(
        text(
            """
            SELECT epoch FROM loanbook.job_epochs
            WHERE job_id = :job_id AND started_by = :subject
            """
        ),
        {"job_id": job_id, "subject": actor.subject},
    )
    if newest is not None and epoch < newest:
        raise Refused(
            "superseded",
            "This job was cancelled, or another worker has taken it over. Stop working on it.",
        )


async def _check_job_has_one_loan(
    conn: AsyncConnection, actor: Actor, job_id: UUID, loan_id: str
) -> None:
    other = await conn.scalar(
        text(
            """
            SELECT loan_id FROM loanbook.change_sets
            WHERE proposed_by = :subject AND job_id = :job_id AND loan_id <> :loan_id LIMIT 1
            """
        ),
        {"subject": actor.subject, "job_id": job_id, "loan_id": loan_id},
    )
    if other is not None:
        raise Refused("wrong_loan", f"This job is for {other}, so it can't propose for {loan_id}.")


async def _audit(conn: AsyncConnection, call: _Call, outcome: Outcome) -> None:
    """The last thing that a transaction writes: nobody else can add a row until it ends."""
    tool_call = current_call.get()
    await append(
        conn,
        Event(
            server="loanbook",
            tool=call.tool,
            outcome=outcome,
            arguments_sha256=(
                tool_call.arguments_sha256 if tool_call else fingerprint(call.arguments)
            ),
            ids=call.ids,
            actor=call.actor,
            job_id=call.job_id,
            tool_use_id=tool_call.tool_use_id if tool_call else None,
        ),
    )
    call.is_logged = True


def _tell_the_server(call: _Call) -> None:
    """Only once the transaction is through, or a call could go without a row. A repeat has none
    yet: the server writes it, with what was found here."""
    if tool_call := current_call.get():
        tool_call.is_logged = call.is_logged
        tool_call.ids = call.ids
        tool_call.job_id = call.job_id


# --- Loading ----------------------------------------------------------------------------


async def _find_change_set(
    conn: AsyncConnection,
    actor: Actor,
    job_id: UUID,
    loan_id: str,
    document_id: str,
    *,
    includes_withdrawn: bool,
) -> UUID | None:
    return await conn.scalar(
        text(
            """
            SELECT change_set_id FROM loanbook.change_sets
            WHERE proposed_by = :subject AND job_id = :job_id
              AND loan_id = :loan_id AND document_id = :document_id
              AND (:includes_withdrawn OR status <> 'withdrawn')
            ORDER BY revision DESC LIMIT 1
            """
        ),
        {
            "includes_withdrawn": includes_withdrawn,
            "subject": actor.subject,
            "job_id": job_id,
            "loan_id": loan_id,
            "document_id": document_id,
        },
    )


async def load_change_set(
    conn: AsyncConnection, change_set_id: UUID, now: dt.datetime
) -> ChangeSet:
    # That a proposal has run out isn't written down anywhere. It follows from the time.
    found = await conn.execute(
        text(
            """
            SELECT change_set_id, loan_id, document_id, document_order, job_id, revision,
                   proposed_by, proposed_by_name, redo_status, rework_no, expires_at,
                   decided_by_name, decided_at,
                   CASE WHEN status = 'pending' AND expires_at <= :now THEN 'expired'
                        ELSE status END AS status,
                   payload_sha256
            FROM loanbook.change_sets WHERE change_set_id = :id
            """
        ),
        {"id": change_set_id, "now": now},
    )
    facilities = await conn.execute(
        text(
            """
            SELECT facility_id, name, source_quote FROM loanbook.proposed_facilities
            WHERE change_set_id = :id ORDER BY facility_id
            """
        ),
        {"id": change_set_id},
    )
    # The old value is the one the line builds on. It is out of date when the newest written
    # version isn't that one, unless the line it builds on is still waiting for a decision.
    # A facility that the loan doesn't have yet is named by the proposal that the line points to.
    # The line is out of date too if the loan has that facility by now under another name.
    # A line that was carried over into a new revision is still the same one to what builds on it.
    # change_id is a version 7 UUID, so sorting by it gives the order the lines were proposed in.
    left_out = await redo.load_left_out(conn, change_set_id)
    lines = await conn.execute(
        text(
            """
            SELECT c.change_id, c.facility_id, c.term_key, d.label AS term_label,
                   coalesce(new_facility.name, f.name) AS facility_name,
                   coalesce(v.value, earlier.new_value) AS old_value,
                   CASE WHEN f.name <> new_facility.name THEN 'out_of_date'
                        WHEN EXISTS (
                          SELECT FROM loanbook.proposed_changes same
                          JOIN loanbook.change_sets same_set USING (change_set_id)
                          WHERE same.status = 'pending' AND same_set.status = 'pending'
                            AND coalesce(same.carried_from, same.change_id)
                                = coalesce(earlier.carried_from, earlier.change_id)
                        ) THEN 'pending'
                        WHEN (current.term_version_id = c.base_term_version_id
                              OR current.change_id = coalesce(earlier.carried_from,
                                                              earlier.change_id)) THEN 'written'
                        WHEN coalesce(c.base_change_id, current.change_id) IS NULL
                             AND c.base_term_version_id IS NULL THEN 'none'
                        ELSE 'out_of_date' END AS old_value_status,
                   CASE WHEN f.name IS NULL THEN new_facility.source_quote END
                     AS new_facility_quote,
                   c.new_value, c.effective_from, c.decided_effective_from,
                   c.base_term_version_id, c.base_change_id,
                   c.source_section, c.source_quote, c.quotes_deleted_text, c.agent_reason,
                   c.status, c.reject_reason
            FROM loanbook.proposed_changes c
            JOIN loanbook.change_sets s USING (change_set_id)
            JOIN loanbook.term_definitions d USING (term_key)
            LEFT JOIN loanbook.term_versions v ON v.term_version_id = c.base_term_version_id
            LEFT JOIN loanbook.proposed_changes earlier ON earlier.change_id = c.base_change_id
            LEFT JOIN LATERAL (
              SELECT n.term_version_id, coalesce(nc.carried_from, nc.change_id) AS change_id
              FROM loanbook.term_versions n
              JOIN loanbook.proposed_changes nc USING (change_id)
              WHERE n.loan_id = s.loan_id AND n.facility_id = c.facility_id
                AND n.term_key = c.term_key
              ORDER BY lower(n.valid) DESC LIMIT 1
            ) current ON true
            LEFT JOIN loanbook.facilities f
              ON f.loan_id = s.loan_id AND f.facility_id = c.facility_id
            LEFT JOIN loanbook.proposed_facilities new_facility
              ON new_facility.change_set_id = c.facility_change_set_id
              AND new_facility.facility_id = c.facility_id
            WHERE c.change_set_id = :id
            ORDER BY c.change_id
            """
        ),
        {"id": change_set_id},
    )
    return ChangeSet.model_validate(
        {
            **found.mappings().one(),
            "facilities": [dict(row) for row in facilities.mappings()],
            "lines": [dict(row) for row in lines.mappings()],
            "left_out": left_out,
        }
    )


async def _newest_written(
    conn: AsyncConnection, loan_id: str, facility_id: str, term_key: str
) -> _Written | None:
    rows = await conn.execute(
        text(
            """
            SELECT v.term_version_id, v.change_id, lower(v.valid) AS starts, s.document_order,
                   v.value ->> 'kind' AS value_kind
            FROM loanbook.term_versions v
            JOIN loanbook.proposed_changes c USING (change_id)
            JOIN loanbook.change_sets s USING (change_set_id)
            WHERE v.loan_id = :loan_id AND v.facility_id = :facility_id AND v.term_key = :term_key
            ORDER BY lower(v.valid) DESC LIMIT 1
            """
        ),
        {"loan_id": loan_id, "facility_id": facility_id, "term_key": term_key},
    )
    row = rows.mappings().one_or_none()
    return None if row is None else _Written(**row)


# --- Saving a proposal ------------------------------------------------------------------


async def _insert_change_set(
    conn: AsyncConnection,
    actor: Actor,
    job_id: UUID,
    loan_id: str,
    filing: Filing,
    status: SetStatus,
) -> UUID:
    row = await conn.execute(
        text(
            """
            INSERT INTO loanbook.change_sets
              (change_set_id, loan_id, document_id, document_order, job_id, revision, rework_no,
               proposed_by, proposed_by_name, status)
            SELECT uuidv7(), :loan_id, :document_id, :document_order, :job_id,
                   coalesce(max(revision), 0) + 1, :rework_no, :subject, :name, :status
            FROM loanbook.change_sets
            WHERE proposed_by = :subject AND job_id = :job_id AND document_id = :document_id
            RETURNING change_set_id
            """
        ),
        {
            "loan_id": loan_id,
            "document_id": filing.document_id,
            "document_order": filing.document_order,
            "job_id": job_id,
            "rework_no": await redo.next_rework_no(conn, actor, job_id, filing.document_id),
            "subject": actor.subject,
            "name": actor.name,
            "status": status,
        },
    )
    return row.scalar_one()


async def _replace(
    conn: AsyncConnection,
    actor: Actor,
    job_id: UUID,
    loan_id: str,
    filing: Filing,
    old: ChangeSet,
) -> UUID:
    """A new draft in place of a proposal that is out of date in part, with the lines that are
    still good. What builds on those goes on building on them."""
    change_set_id = await _insert_change_set(conn, actor, job_id, loan_id, filing, "draft")
    both = {"old": old.change_set_id, "new": change_set_id}
    await conn.execute(
        text(
            """
            INSERT INTO loanbook.proposed_facilities
              (change_set_id, facility_id, name, source_quote)
            SELECT :new, f.facility_id, f.name, f.source_quote
            FROM loanbook.proposed_facilities f
            WHERE f.change_set_id = :old AND NOT EXISTS (
              SELECT FROM loanbook.facilities known
              WHERE known.loan_id = :loan_id AND known.facility_id = f.facility_id)
            """
        ),
        {**both, "loan_id": loan_id},
    )
    await conn.execute(
        text(
            """
            INSERT INTO loanbook.proposed_changes
              (change_id, change_set_id, facility_id, term_key, new_value, is_conditional,
               effective_from, base_term_version_id, base_change_id, source_section,
               source_quote, quotes_deleted_text, facility_change_set_id, agent_reason, status,
               carried_from)
            SELECT uuidv7(), :new, facility_id, term_key, new_value, is_conditional,
                   effective_from, base_term_version_id, base_change_id, source_section,
                   source_quote, quotes_deleted_text,
                   CASE WHEN facility_change_set_id = :old
                        THEN (SELECT f.change_set_id FROM loanbook.proposed_facilities f
                              WHERE f.change_set_id = :new AND f.facility_id = c.facility_id)
                        ELSE facility_change_set_id END,
                   agent_reason, 'pending', coalesce(carried_from, change_id)
            FROM (SELECT * FROM loanbook.proposed_changes
                  WHERE change_set_id = :old AND status = 'pending' ORDER BY change_id) c
            """
        ),
        both,
    )
    await redo.withdraw(conn, old.change_set_id)
    return change_set_id


async def _set_status(conn: AsyncConnection, change_set_id: UUID, status: SetStatus) -> None:
    await conn.execute(
        text("UPDATE loanbook.change_sets SET status = :status WHERE change_set_id = :id"),
        {"id": change_set_id, "status": status},
    )


def _is_already_in(
    change_set: ChangeSet,
    lines: Sequence[ProposedLine],
    facilities: Sequence[ProposedFacility],
) -> bool:
    saved = [_as_proposed(line) for line in change_set.lines]
    return all(line in saved for line in lines) and all(
        facility in change_set.facilities for facility in facilities
    )


def _as_proposed(line: ChangeLine) -> ProposedLine:
    return ProposedLine.model_validate(line.model_dump(include=set(ProposedLine.model_fields)))


async def _save_facility(
    conn: AsyncConnection,
    loan_id: str,
    change_set_id: UUID,
    facility: ProposedFacility,
    sections: Sequence[Section],
) -> None:
    if not any(find_quote(section, facility.source_quote) == "current" for section in sections):
        raise Refused(
            "quote_not_found",
            f"The quote for facility {facility.facility_id} isn't in the filing's current text, "
            "word for word.",
        )
    if await _facility_exists(conn, loan_id, facility.facility_id):
        raise Refused("wrong_facility", f"Facility {facility.facility_id} already exists.")
    await _check_name_is_free(conn, loan_id, change_set_id, facility)
    await conn.execute(
        text(
            """
            INSERT INTO loanbook.proposed_facilities
              (change_set_id, facility_id, name, source_quote)
            VALUES (:change_set_id, :facility_id, :name, :source_quote)
            ON CONFLICT (change_set_id, facility_id)
              DO UPDATE SET name = excluded.name, source_quote = excluded.source_quote
            """
        ),
        {"change_set_id": change_set_id, **facility.model_dump()},
    )


async def _check_name_is_free(
    conn: AsyncConnection, loan_id: str, change_set_id: UUID, facility: ProposedFacility
) -> None:
    """A person tells facilities apart by their names, so two can't look the same. One that was
    only proposed doesn't count any more once it was rejected, unless a line still rests on it."""
    known = await conn.execute(
        text(
            """
            SELECT facility_id, name FROM loanbook.facilities WHERE loan_id = :loan_id
            UNION ALL
            SELECT p.facility_id, p.name FROM loanbook.change_sets this
            JOIN loanbook.change_sets s ON s.loan_id = this.loan_id AND s.job_id = this.job_id
              AND s.proposed_by = this.proposed_by
            JOIN loanbook.proposed_facilities p ON p.change_set_id = s.change_set_id
            WHERE this.change_set_id = :change_set_id AND (
              s.status IN ('draft', 'pending') OR EXISTS (
                SELECT FROM loanbook.proposed_changes c JOIN loanbook.change_sets w
                  USING (change_set_id)
                WHERE c.facility_change_set_id = p.change_set_id
                  AND c.facility_id = p.facility_id AND c.status = 'pending'
                  AND w.status IN ('draft', 'pending')))
            """
        ),
        {"loan_id": loan_id, "change_set_id": change_set_id},
    )
    for row in known:
        if row.facility_id != facility.facility_id and looks_of(row.name) == looks_of(
            facility.name
        ):
            raise Refused(
                "wrong_facility",
                f"Facility {row.facility_id} has that name already. Use its id, or the full name "
                "that the filing gives the new one.",
            )


async def _facility_exists(conn: AsyncConnection, loan_id: str, facility_id: str) -> bool:
    found = await conn.scalar(
        text(
            """
            SELECT EXISTS (SELECT FROM loanbook.facilities
                           WHERE loan_id = :loan_id AND facility_id = :facility_id)
            """
        ),
        {"loan_id": loan_id, "facility_id": facility_id},
    )
    return bool(found)


async def _save_line(
    conn: AsyncConnection,
    actor: Actor,
    job_id: UUID,
    loan_id: str,
    filing: Filing,
    change_set_id: UUID,
    line: ProposedLine,
    section: Section | None,
) -> None:
    """Check one line and save it in the draft, replacing an earlier line for the same term."""
    await _check_term(conn, line)
    facility_set_id = await _find_facility(
        conn, actor, job_id, loan_id, filing, change_set_id, line.facility_id
    )
    quotes_deleted_text = _check_quote(line, section)
    base = await _find_base(
        conn, actor, job_id, loan_id, filing, line.facility_id, line.term_key, line.effective_from
    )
    _check_removal(line, base)
    await conn.execute(
        text(
            """
            INSERT INTO loanbook.proposed_changes
              (change_id, change_set_id, facility_id, term_key, new_value, is_conditional,
               effective_from, base_term_version_id, base_change_id,
               source_section, source_quote, quotes_deleted_text, facility_change_set_id,
               agent_reason, status)
            VALUES (uuidv7(), :change_set_id, :facility_id, :term_key, CAST(:new_value AS jsonb),
                    :is_conditional, :effective_from, :base_term_version_id, :base_change_id,
                    :source_section, :source_quote, :quotes_deleted_text, :facility_set_id,
                    :agent_reason, 'pending')
            ON CONFLICT (change_set_id, facility_id, term_key) DO UPDATE SET
              new_value = excluded.new_value, is_conditional = excluded.is_conditional,
              effective_from = excluded.effective_from,
              base_term_version_id = excluded.base_term_version_id,
              base_change_id = excluded.base_change_id,
              source_section = excluded.source_section, source_quote = excluded.source_quote,
              quotes_deleted_text = excluded.quotes_deleted_text,
              facility_change_set_id = excluded.facility_change_set_id,
              agent_reason = excluded.agent_reason,
              carried_from = CASE  -- with another value or date, it isn't the same line any more
                WHEN proposed_changes.new_value = excluded.new_value
                 AND proposed_changes.effective_from IS NOT DISTINCT FROM excluded.effective_from
                THEN proposed_changes.carried_from END
            """
        ),
        {
            "change_set_id": change_set_id,
            "facility_id": line.facility_id,
            "term_key": line.term_key,
            "new_value": _value_json(line.new_value),
            "is_conditional": line.effective_from is None,
            "effective_from": line.effective_from,
            "base_term_version_id": base.term_version_id,
            "base_change_id": base.change_id,
            "source_section": line.source_section,
            "source_quote": line.source_quote,
            "quotes_deleted_text": quotes_deleted_text,
            "facility_set_id": facility_set_id,
            "agent_reason": line.agent_reason,
        },
    )


async def _refresh_base(
    conn: AsyncConnection,
    actor: Actor,
    job_id: UUID,
    loan_id: str,
    filing: Filing,
    change_set_id: UUID,
    line: ChangeLine,
) -> None:
    """Look again at what a draft line builds on, in case a decision was made since. All lines of
    a proposal then name a new facility alike, even if it was proposed again after some of them."""
    facility_set_id = await _find_facility(
        conn, actor, job_id, loan_id, filing, change_set_id, line.facility_id
    )
    base = await _find_base(
        conn, actor, job_id, loan_id, filing, line.facility_id, line.term_key, line.effective_from
    )
    _check_removal(line, base)
    await conn.execute(
        text(
            """
            UPDATE loanbook.proposed_changes
            SET base_term_version_id = :term_version_id, base_change_id = :base_change_id,
                facility_change_set_id = :facility_set_id
            WHERE change_id = :change_id
            """
        ),
        {
            "change_id": line.change_id,
            "term_version_id": base.term_version_id,
            "base_change_id": base.change_id,
            "facility_set_id": facility_set_id,
        },
    )


def _check_removal(line: ProposedLine | ChangeLine, base: _Base) -> None:
    if line.new_value.kind == base.value_kind == "removed":
        raise Refused("nothing_to_remove", f"{line.term_key} has no value to remove.")


async def _check_term(conn: AsyncConnection, line: ProposedLine) -> None:
    rows = await conn.execute(
        text(
            """
            SELECT value_kind, is_per_facility FROM loanbook.term_definitions
            WHERE term_key = :term_key
            """
        ),
        {"term_key": line.term_key},
    )
    definition: RowMapping | None = rows.mappings().one_or_none()
    if definition is None:
        raise Refused("not_found", f"The loan book doesn't track a term called {line.term_key}.")
    if line.new_value.kind not in (definition["value_kind"], "removed"):
        raise Refused(
            "wrong_kind",
            f"{line.term_key} takes a value of kind {definition['value_kind']}, "
            f"not {line.new_value.kind}.",
        )
    if definition["is_per_facility"] == (line.facility_id == WHOLE_LOAN):
        wanted = "names one facility" if definition["is_per_facility"] else "uses 'all'"
        raise Refused("wrong_facility", f"{line.term_key} {wanted}, not '{line.facility_id}'.")


async def _find_facility(
    conn: AsyncConnection,
    actor: Actor,
    job_id: UUID,
    loan_id: str,
    filing: Filing,
    change_set_id: UUID,
    facility_id: str,
) -> UUID | None:
    """The proposal that adds the facility: this one, or a submitted one of the same job for an
    earlier filing. None if the loan has the facility."""
    if await _facility_exists(conn, loan_id, facility_id):
        return None
    found = await conn.scalar(
        text(
            """
            SELECT s.change_set_id FROM loanbook.proposed_facilities p
            JOIN loanbook.change_sets s USING (change_set_id)
            WHERE p.facility_id = :facility_id AND s.loan_id = :loan_id
              AND s.proposed_by = :subject AND s.job_id = :job_id
              AND (s.change_set_id = :change_set_id
                   OR s.document_order < :document_order AND s.status IN ('pending', 'decided'))
            ORDER BY s.document_order DESC LIMIT 1
            """
        ),
        {
            "facility_id": facility_id,
            "loan_id": loan_id,
            "subject": actor.subject,
            "job_id": job_id,
            "change_set_id": change_set_id,
            "document_order": filing.document_order,
        },
    )
    if found is None:
        raise Refused(
            "unknown_facility",
            f"There is no facility {facility_id}. Propose it with its name and a quote first.",
        )
    return found


def _check_quote(line: ProposedLine, section: Section | None) -> bool:
    """Refuse a quote that isn't there. True if it is of deleted words, for a removed term."""
    if section is None:
        raise Refused("quote_not_found", f"The filing has no section {line.source_section}.")
    match find_quote(section, line.source_quote):
        case "current":
            return False
        case "deleted" if line.new_value.kind == "removed":
            return True
        case "deleted":
            raise Refused(
                "quote_is_deleted",
                f"Section {line.source_section} strikes out words in the quote for "
                f"{line.term_key}. Quote what it says now. Only a removed term can be shown with "
                "deleted words.",
            )
    raise Refused(
        "quote_not_found",
        f"The quote for {line.term_key} isn't in section {line.source_section}, word for word. "
        "Read the section again and copy the words exactly.",
    )


async def _find_base(
    conn: AsyncConnection,
    actor: Actor,
    job_id: UUID,
    loan_id: str,
    filing: Filing,
    facility_id: str,
    term_key: str,
    effective_from: dt.date | None,
) -> _Base:
    """The newest earlier value of the term, written or still pending in the same job."""
    written = await _newest_written(conn, loan_id, facility_id, term_key)
    if written is not None and written.document_order == filing.document_order:
        raise Refused("already_written", f"The {term_key} from this filing is already written.")
    if written is not None and written.document_order > filing.document_order:
        raise Refused("out_of_order", f"A later filing already changed {term_key}.")

    rows = await conn.execute(
        text(
            """
            SELECT c.change_id, c.effective_from, s.document_order,
                   c.new_value ->> 'kind' AS value_kind
            FROM loanbook.proposed_changes c
            JOIN loanbook.change_sets s USING (change_set_id)
            WHERE s.loan_id = :loan_id AND s.proposed_by = :subject AND s.job_id = :job_id
              AND c.facility_id = :facility_id AND c.term_key = :term_key
              AND s.status = 'pending' AND c.status = 'pending'
              AND s.document_order < :document_order
            ORDER BY s.document_order DESC, s.revision DESC LIMIT 1
            """
        ),
        {
            "loan_id": loan_id,
            "subject": actor.subject,
            "job_id": job_id,
            "facility_id": facility_id,
            "term_key": term_key,
            "document_order": filing.document_order,
        },
    )
    pending = rows.mappings().one_or_none()
    if pending is not None and (
        written is None or pending["document_order"] > written.document_order
    ):
        base = _Base(None, pending["change_id"], pending["effective_from"], pending["value_kind"])
    elif written is not None:
        base = _Base(written.term_version_id, None, written.starts, written.value_kind)
    else:
        base = _Base()
    if effective_from is not None and base.starts is not None and effective_from <= base.starts:
        raise Refused(
            "out_of_order",
            f"{term_key} would change on {effective_from}, but the value before it "
            f"starts on {base.starts}.",
        )
    return base


# --- Writing a decision -----------------------------------------------------------------


def _check_every_line_is_answered(
    change_set: ChangeSet, decision: Decision
) -> dict[UUID, LineDecision]:
    """A complete answer by line. Raises before anything is written if it isn't one."""
    answers = {answer.change_id: answer for answer in decision.lines}
    if len(answers) != len(decision.lines) or answers.keys() != {
        line.change_id for line in change_set.lines
    }:
        raise Refused("decision_incomplete", "Decide every line of the proposal, once each.")
    for line in change_set.lines:
        answer = answers[line.change_id]
        needs_date = answer.is_approved and line.is_conditional
        if needs_date and answer.effective_from is None:
            raise Refused(
                "decision_incomplete", f"{line.term_label} needs the date its conditions were met."
            )
        if not needs_date and answer.effective_from is not None:
            raise Refused(
                "decision_incomplete",
                f"{line.term_label} takes a date only when a conditional change is approved.",
            )
        if answer.is_approved == bool(answer.reject_reason):
            raise Refused(
                "decision_incomplete",
                f"{line.term_label} takes a reason when it is rejected, and only then.",
            )
        if answer.reject_reason == CONDITIONS_NOT_MET and not line.is_conditional:
            raise Refused(
                "decision_incomplete", f"{line.term_label} doesn't wait for any conditions."
            )
    return answers


def _check_no_date_is_ahead(
    change_set: ChangeSet, answers: Mapping[UUID, LineDecision], now: dt.datetime
) -> None:
    """Conditions that were met were met by today. A slip of the keyboard could otherwise put a
    term years ahead, and nothing before that day could be written any more."""
    today = now.astimezone(EASTERN).date()
    for line in change_set.lines:
        met = answers[line.change_id].effective_from
        if met is not None and met > today:
            raise Refused(
                "decision_incomplete",
                f"The conditions of {line.term_label} can't have been met on {met}. That day is "
                "still to come.",
            )


async def _judge(
    conn: AsyncConnection, loan_id: str, line: ChangeLine, answer: LineDecision
) -> LineStatus:
    """What becomes of one line. An approved line must build on the term as it is now."""
    if not answer.is_approved:
        return "rejected"
    if line.old_value_status not in ("none", "written"):
        return "stale"
    current = await _newest_written(conn, loan_id, line.facility_id, line.term_key)
    starts = line.effective_from or answer.effective_from
    if current is not None and starts is not None and starts <= current.starts:
        raise Refused(
            "out_of_order",
            f"{line.term_label} ({line.facility_name}) can't change on {starts}, because its "
            f"current value starts on {current.starts}. Nothing was written.",
        )
    return "applied"


async def _write_version(
    conn: AsyncConnection,
    actor: Actor,
    now: dt.datetime,
    change_set: ChangeSet,
    line: ChangeLine,
    answer: LineDecision,
) -> int:
    """Close the current version on the day the new one starts, then write the new one."""
    term = {
        "loan_id": change_set.loan_id,
        "facility_id": line.facility_id,
        "term_key": line.term_key,
        "starts": line.effective_from or answer.effective_from,
    }
    if not await _facility_exists(conn, change_set.loan_id, line.facility_id):
        await conn.execute(
            text(
                "INSERT INTO loanbook.facilities (loan_id, facility_id, name) "
                "VALUES (:loan_id, :facility_id, :name)"
            ),
            {
                "loan_id": change_set.loan_id,
                "facility_id": line.facility_id,
                "name": line.facility_name,
            },
        )
    await conn.execute(
        text(
            """
            UPDATE loanbook.term_versions
            SET valid = daterange(lower(valid), :starts)
            WHERE loan_id = :loan_id AND facility_id = :facility_id AND term_key = :term_key
              AND upper_inf(valid)
            """
        ),
        term,
    )
    written = await conn.execute(
        text(
            """
            INSERT INTO loanbook.term_versions
              (loan_id, facility_id, term_key, value, valid, change_id,
               approved_by, approved_by_name, approved_at)
            VALUES (:loan_id, :facility_id, :term_key, CAST(:value AS jsonb),
                    daterange(:starts, NULL), :change_id, :subject, :name, :now)
            RETURNING term_version_id
            """
        ),
        {
            **term,
            "value": _value_json(line.new_value),
            "change_id": line.change_id,
            "subject": actor.subject,
            "name": actor.name,
            "now": now,
        },
    )
    return written.scalar_one()


async def _check_is_a_repeat(
    conn: AsyncConnection, actor: Actor, change_set: ChangeSet, decision_sha256: str
) -> None:
    """The same person sending the same decision again gets the first result back."""
    rows = await conn.execute(
        text(
            """
            SELECT decided_by, decided_by_name, decision_sha256
            FROM loanbook.change_sets WHERE change_set_id = :id
            """
        ),
        {"id": change_set.change_set_id},
    )
    first = rows.mappings().one()
    if first["decided_by"] != actor.subject or first["decision_sha256"] != decision_sha256:
        raise Refused("already_decided", f"{first['decided_by_name']} already decided this one.")


async def _load_result(conn: AsyncConnection, change_set_id: UUID) -> dict[str, Any]:
    decided = await conn.execute(
        text(
            """
            SELECT change_set_id, decided_by_name, decided_at
            FROM loanbook.change_sets WHERE change_set_id = :id
            """
        ),
        {"id": change_set_id},
    )
    lines = await conn.execute(
        text(
            """
            SELECT c.change_id, c.status, v.term_version_id
            FROM loanbook.proposed_changes c
            LEFT JOIN loanbook.term_versions v USING (change_id)
            WHERE c.change_set_id = :id ORDER BY c.change_id
            """
        ),
        {"id": change_set_id},
    )
    return {**decided.mappings().one(), "lines": [dict(row) for row in lines.mappings()]}
