"""What happens to proposals when something before them changes, and what is done again.

The SQL behind the rules in ``rules.py``. Everything here runs in a transaction of ``service.py``,
which has locked the loan.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from loan_desk.loanbook import rules
from loan_desk.loanbook.models import (
    CONDITIONS_NOT_MET,
    MOST_REWORKS,
    Actor,
    ChangeLine,
    ChangeSet,
    LineDecision,
    LineStatus,
    ProposedLine,
    RedoStatus,
    Refused,
    SetStatus,
)
from loan_desk.ports import Filing


@dataclass(frozen=True)
class TooLate:
    """A line that a job can't propose, because the term has been changed on a later day."""

    actor: Actor
    job_id: UUID
    loan_id: str
    document_id: str
    line: ProposedLine | ChangeLine
    reason: str


async def note_left_out(conn: AsyncConnection, it: TooLate) -> None:
    """So that people hear of it. The agent may still find a better date, or leave the line out."""
    await conn.execute(
        text(
            """
            INSERT INTO loanbook.left_out_changes
              (loan_id, document_id, job_id, proposed_by, facility_id, term_key, new_value, reason)
            VALUES (:loan_id, :document_id, :job_id, :subject, :facility_id, :term_key,
                    CAST(:new_value AS jsonb), :reason)
            ON CONFLICT (proposed_by, job_id, document_id, facility_id, term_key)
              DO UPDATE SET new_value = excluded.new_value, reason = excluded.reason
            """
        ),
        {
            "loan_id": it.loan_id,
            "document_id": it.document_id,
            "job_id": it.job_id,
            "subject": it.actor.subject,
            "facility_id": it.line.facility_id,
            "term_key": it.line.term_key,
            "new_value": it.line.new_value.model_dump_json(),
            "reason": it.reason,
        },
    )


async def load_left_out(conn: AsyncConnection, change_set_id: UUID) -> Sequence[dict[str, Any]]:
    """Without the terms that the job could propose for this filing in the end."""
    rows = await conn.execute(
        text(
            """
            SELECT o.facility_id, coalesce(f.name, o.facility_id) AS facility_name,
                   o.term_key, d.label AS term_label, o.new_value, o.reason
            FROM loanbook.change_sets this
            JOIN loanbook.left_out_changes o
              ON o.proposed_by = this.proposed_by AND o.job_id = this.job_id
              AND o.document_id = this.document_id
            JOIN loanbook.term_definitions d USING (term_key)
            LEFT JOIN loanbook.facilities f
              ON f.loan_id = o.loan_id AND f.facility_id = o.facility_id
            WHERE this.change_set_id = :id AND NOT EXISTS (
              SELECT FROM loanbook.change_sets s
              JOIN loanbook.proposed_changes c USING (change_set_id)
              WHERE s.proposed_by = this.proposed_by AND s.job_id = this.job_id
                AND s.document_id = this.document_id
                AND c.facility_id = o.facility_id AND c.term_key = o.term_key
                AND c.status NOT IN ('stale', 'withdrawn'))
            ORDER BY d.label, o.facility_id
            """
        ),
        {"id": change_set_id},
    )
    return [dict(row) for row in rows.mappings()]


async def set_stale(conn: AsyncConnection, change_ids: Sequence[UUID]) -> None:
    await conn.execute(
        text(
            "UPDATE loanbook.proposed_changes SET status = 'stale' "
            "WHERE change_id = ANY(CAST(:ids AS uuid[]))"
        ),
        {"ids": list(change_ids)},
    )


async def find_what_builds_on(conn: AsyncConnection, change_set_id: UUID) -> Sequence[str]:
    """The filings whose undecided proposals rest on this one, latest first. They may name an
    earlier revision of it, whose lines were carried over."""
    found = await conn.scalars(
        text(
            """
            SELECT s.document_id FROM loanbook.change_sets this
            JOIN loanbook.change_sets s
              ON s.loan_id = this.loan_id AND s.job_id = this.job_id
              AND s.proposed_by = this.proposed_by AND s.document_order > this.document_order
            JOIN loanbook.proposed_changes c ON c.change_set_id = s.change_set_id
            LEFT JOIN loanbook.proposed_changes base ON base.change_id = c.base_change_id
            LEFT JOIN loanbook.change_sets names_it
              ON names_it.change_set_id = c.facility_change_set_id
            WHERE this.change_set_id = :id AND s.status IN ('draft', 'pending')
              AND c.status = 'pending'
              AND (coalesce(base.carried_from, base.change_id) IN (
                     SELECT coalesce(own.carried_from, own.change_id)
                     FROM loanbook.proposed_changes own WHERE own.change_set_id = :id)
                   OR names_it.document_id = this.document_id)
            GROUP BY s.document_id, s.document_order ORDER BY s.document_order DESC
            """
        ),
        {"id": change_set_id},
    )
    return found.all()


@dataclass(frozen=True)
class _Standing:
    """What ``rules.settled_filings`` needs to know of a proposal."""

    document_id: str
    job_id: UUID
    proposed_by: str
    revision: int
    status: SetStatus
    redo_status: RedoStatus


async def standings(conn: AsyncConnection, loan_id: str) -> Sequence[_Standing]:
    rows = await conn.execute(
        text(
            """
            SELECT document_id, job_id, proposed_by, revision, status, redo_status
            FROM loanbook.change_sets WHERE loan_id = :loan_id
            """
        ),
        {"loan_id": loan_id},
    )
    return [_Standing(**row) for row in rows.mappings()]


async def settled_filings(conn: AsyncConnection, loan_id: str) -> Collection[str]:
    return rules.settled_filings(await standings(conn, loan_id))


def settled_already(document_id: str) -> Refused:
    return Refused("already_settled", f"{document_id} is settled already, by another job.")


def held_up_by(
    change_set: ChangeSet, filings: Sequence[Filing], settled: Collection[str]
) -> tuple[str, ...]:
    return tuple(
        filing.document_id
        for filing in filings
        if filing.document_order < change_set.document_order and filing.document_id not in settled
    )


async def next_rework_no(
    conn: AsyncConnection, actor: Actor, job_id: UUID, document_id: str
) -> int:
    """One more than in the last decision if that one rejected something. Other reasons to do a
    filing again don't count, and nor does a line whose conditions won't be met."""
    before = await conn.scalar(
        text(
            """
            SELECT s.rework_no + CAST(EXISTS (
                     SELECT FROM loanbook.proposed_changes c
                     WHERE c.change_set_id = s.change_set_id AND c.status = 'rejected'
                       AND c.reject_reason <> :conditions_not_met) AS int)
            FROM loanbook.change_sets s
            WHERE s.proposed_by = :subject AND s.job_id = :job_id
              AND s.document_id = :document_id AND s.status = 'decided'
            ORDER BY s.revision DESC LIMIT 1
            """
        ),
        {
            "conditions_not_met": CONDITIONS_NOT_MET,
            "subject": actor.subject,
            "job_id": job_id,
            "document_id": document_id,
        },
    )
    return min(before or 0, MOST_REWORKS)


async def check_is_open(
    conn: AsyncConnection, actor: Actor, job_id: UUID, loan_id: str, document_id: str
) -> None:
    """Nobody could decide on a proposal for a filing that another job has settled."""
    others = [
        standing
        for standing in await standings(conn, loan_id)
        if (standing.proposed_by, standing.job_id) != (actor.subject, job_id)
    ]
    if document_id in rules.settled_filings(others):
        raise settled_already(document_id)


async def check_not_rejected_for_good(
    conn: AsyncConnection, loan_id: str, document_id: str, lines: Sequence[ProposedLine]
) -> None:
    rows = await conn.execute(
        text(
            """
            SELECT c.facility_id, c.term_key FROM loanbook.proposed_changes c
            JOIN loanbook.change_sets s USING (change_set_id)
            WHERE s.loan_id = :loan_id AND s.document_id = :document_id
              AND s.status = 'decided' AND c.status = 'rejected'
              AND (c.reject_reason = :conditions_not_met OR s.rework_no >= :most_reworks)
            """
        ),
        {
            "loan_id": loan_id,
            "document_id": document_id,
            "conditions_not_met": CONDITIONS_NOT_MET,
            "most_reworks": MOST_REWORKS,
        },
    )
    dropped = {(row.facility_id, row.term_key) for row in rows}
    for line in lines:
        if (line.facility_id, line.term_key) in dropped:
            raise Refused(
                "rejected_for_good",
                f"A person has rejected {line.term_key} ({line.facility_id}) from this filing for "
                "good. Leave it out.",
            )


async def withdraw(conn: AsyncConnection, change_set_id: UUID) -> None:
    """A line that was out of date stays marked as that. It says what the agent had to do again."""
    for table, which in (("proposed_changes", "AND status <> 'stale'"), ("change_sets", "")):
        await conn.execute(
            text(
                f"UPDATE loanbook.{table} SET status = 'withdrawn' "
                f"WHERE change_set_id = :change_set_id {which}"
            ),
            {"change_set_id": change_set_id},
        )


async def close_redos(conn: AsyncConnection, change_set_id: UUID) -> None:
    """This is the answer to what had to be done again. Not when it is submitted, but when it is
    decided: if the job were cancelled in between, the change would be lost. If it settles the
    filing, that is also the end of what other jobs had to do for it."""
    await conn.execute(
        text(
            """
            UPDATE loanbook.change_sets s SET redo_status = 'closed'
            FROM loanbook.change_sets answer
            WHERE answer.change_set_id = :id AND s.redo_status = 'open'
              AND s.change_set_id <> answer.change_set_id
              AND s.loan_id = answer.loan_id AND s.document_id = answer.document_id
              AND (answer.redo_status <> 'open' OR (
                     s.proposed_by = answer.proposed_by AND s.job_id = answer.job_id
                     AND s.revision < answer.revision))
            """
        ),
        {"id": change_set_id},
    )


async def mark_stale(conn: AsyncConnection, loan_id: str) -> Sequence[UUID]:
    """Look at every undecided line again, in every job. One is out of date when the newest value
    before it isn't the one that it builds on any more, when the loan has its facility under
    another name by now, or when it would change a term on or before the day on which the current
    value starts. Gives the lines that are."""
    found: list[UUID] = []
    while newly := (await conn.scalars(text(_STALE_LINES), {"loan_id": loan_id})).all():
        found += newly  # what builds on these is next
    return found


_STALE_LINES = """
UPDATE loanbook.proposed_changes SET status = 'stale'
WHERE change_id IN (
  SELECT c.change_id FROM loanbook.proposed_changes c
  JOIN loanbook.change_sets s USING (change_set_id)
  LEFT JOIN loanbook.term_versions base_version
    ON base_version.term_version_id = c.base_term_version_id
  LEFT JOIN loanbook.proposed_changes base
    ON base.change_id = coalesce(c.base_change_id, base_version.change_id)
  LEFT JOIN LATERAL (
    SELECT coalesce(wc.carried_from, wc.change_id) AS line, lower(v.valid) AS starts,
           ws.document_order
    FROM loanbook.term_versions v
    JOIN loanbook.proposed_changes wc USING (change_id)
    JOIN loanbook.change_sets ws USING (change_set_id)
    WHERE v.loan_id = s.loan_id AND v.facility_id = c.facility_id AND v.term_key = c.term_key
    ORDER BY lower(v.valid) DESC LIMIT 1
  ) written ON true
  LEFT JOIN LATERAL (
    SELECT coalesce(pc.carried_from, pc.change_id) AS line, ps.document_order
    FROM loanbook.proposed_changes pc
    JOIN loanbook.change_sets ps USING (change_set_id)
    WHERE ps.loan_id = s.loan_id AND ps.proposed_by = s.proposed_by AND ps.job_id = s.job_id
      AND pc.facility_id = c.facility_id AND pc.term_key = c.term_key
      AND ps.status = 'pending' AND pc.status = 'pending'
      AND ps.document_order < s.document_order
    ORDER BY ps.document_order DESC, ps.revision DESC LIMIT 1
  ) waiting ON true
  LEFT JOIN loanbook.facilities f ON f.loan_id = s.loan_id AND f.facility_id = c.facility_id
  LEFT JOIN loanbook.proposed_facilities named
    ON named.change_set_id = c.facility_change_set_id AND named.facility_id = c.facility_id
  WHERE s.loan_id = :loan_id AND s.status = 'pending' AND c.status = 'pending'
    AND (f.name <> named.name
         OR written.document_order >= s.document_order
         OR CASE WHEN waiting.document_order > coalesce(written.document_order, -1)
                 THEN waiting.line IS DISTINCT FROM coalesce(base.carried_from, base.change_id)
                 ELSE written.line IS DISTINCT FROM coalesce(base.carried_from, base.change_id)
                      OR c.effective_from <= written.starts
            END)
)
RETURNING change_id
"""


def redo_after(
    change_set: ChangeSet,
    answers: Mapping[UUID, LineDecision],
    outcomes: Mapping[UUID, LineStatus],
) -> RedoStatus:
    """A rejected line goes back to the agent, up to twice. One whose conditions won't be met
    doesn't, and nobody has said no to a stale one."""
    goes_back = any(
        status == "stale"
        or (
            status == "rejected"
            and change_set.rework_no < MOST_REWORKS
            and answers[change_id].reject_reason != CONDITIONS_NOT_MET
        )
        for change_id, status in outcomes.items()
    )
    return "open" if goes_back else "none"
