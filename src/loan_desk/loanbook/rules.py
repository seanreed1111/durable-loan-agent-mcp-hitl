"""When a filing is done with, and when its proposal has to be made again.

Plain functions without a database, so that the loan book, the worker and the page go by the same
rules. A job has one *latest* proposal for each filing: its newest one that wasn't withdrawn.
"""

from collections.abc import Collection, Iterable, Sequence
from typing import Protocol
from uuid import UUID

from loan_desk.loanbook.models import (
    CONDITIONS_NOT_MET,
    MOST_REWORKS,
    ChangeLine,
    ChangeSet,
    LeftOut,
    NotWritten,
    RedoStatus,
    SetStatus,
)


class Standing(Protocol):
    """The part of a proposal that these rules need."""

    @property
    def document_id(self) -> str: ...
    @property
    def job_id(self) -> UUID: ...
    @property
    def proposed_by(self) -> str: ...
    @property
    def revision(self) -> int: ...
    @property
    def status(self) -> SetStatus: ...
    @property
    def redo_status(self) -> RedoStatus: ...


def latest[S: Standing](change_sets: Iterable[S]) -> Sequence[S]:
    """Of each job and person, for each filing. Anybody can use a job's id for a proposal, so the
    person belongs to it."""
    newest: dict[tuple[str, UUID, str], S] = {}
    for change_set in sorted(change_sets, key=lambda s: s.revision):
        if change_set.status != "withdrawn":
            key = (change_set.proposed_by, change_set.job_id, change_set.document_id)
            newest[key] = change_set
    return list(newest.values())


def settles(change_set: Standing) -> bool:
    """Is a filing done with, if this is a job's latest proposal for it?"""
    return change_set.status == "no_changes" or (
        change_set.status == "decided" and change_set.redo_status != "open"
    )


def settled_filings(change_sets: Iterable[Standing]) -> Collection[str]:
    return {s.document_id for s in latest(change_sets) if settles(s)}


def is_undecided(change_set: Standing) -> bool:
    """A person can still decide on it, or renew it."""
    return change_set.status in ("pending", "expired")


def needs_redo(change_set: ChangeSet) -> bool:
    """Does the agent have to propose part of it again?"""
    if is_undecided(change_set):
        return any(line.status == "stale" for line in change_set.lines)
    return change_set.status == "decided" and change_set.redo_status == "open"


def is_rejected_for_good(change_set: ChangeSet, line: ChangeLine) -> bool:
    return (
        change_set.status == "decided"
        and line.status == "rejected"
        and (line.reject_reason == CONDITIONS_NOT_MET or change_set.rework_no >= MOST_REWORKS)
    )


def not_written(
    everything: Sequence[ChangeSet], jobs: Collection[tuple[UUID, str]]
) -> Sequence[NotWritten]:
    """What a job has to report once it is done: the changes that didn't become a loan term and
    won't, oldest filing first. ``jobs`` are the job itself, with whoever started it, and those that
    ended without a report since the last one. It covers the filings that they settled.

    For each term of a filing it is the last try, and only if none was written by any job. What a
    person said no to in a job before this one counts as well, and so does what the loan book
    couldn't take any more."""
    mine = [s for s in everything if (s.job_id, s.proposed_by) in jobs]
    filings = {s.document_id for s in latest(mine) if settles(s)}
    last: dict[tuple[int, str, str], NotWritten] = {}
    written: set[tuple[int, str, str]] = set()
    for change_set in sorted(everything, key=lambda s: (s.document_order, s.change_set_id)):
        if change_set.document_id not in filings:
            continue
        counts = change_set.status == "decided" or change_set in mine
        for left_out in change_set.left_out if counts else ():
            key = (change_set.document_order, left_out.facility_id, left_out.term_key)
            last[key] = _not_written(change_set, left_out, "it came too late")
        for line in change_set.lines:
            key = (change_set.document_order, line.facility_id, line.term_key)
            if line.status == "applied":
                written.add(key)
            elif line.status in ("rejected", "stale") and counts:
                last[key] = _not_written(change_set, line, _why_not(line))
    return [last[key] for key in sorted(last.keys() - written)]


def _not_written(change_set: ChangeSet, line: ChangeLine | LeftOut, why: str) -> NotWritten:
    return NotWritten(
        document_id=change_set.document_id,
        term=f"{line.term_label}, {line.facility_name}",
        value=str(line.new_value),
        why=why,
    )


def _why_not(line: ChangeLine) -> str:
    if line.status == "stale":
        return "what it builds on has changed"
    if line.reject_reason == CONDITIONS_NOT_MET:
        return "its conditions won't be met"
    return "rejected"
