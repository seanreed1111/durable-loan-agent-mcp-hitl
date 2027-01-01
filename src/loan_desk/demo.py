"""What the `desk demo` and `desk loan` commands show and ask in the terminal. ``audit/show.py``
has the `desk audit` ones.

The rules live in the loan book. This file only puts its answers into words. Text that comes from
a filing goes through ``printable``, so it can't send control codes to the approver's terminal.
"""

import datetime as dt
import textwrap
from collections.abc import Awaitable, Callable, Collection, Sequence
from uuid import NAMESPACE_URL, UUID, uuid5

from loan_desk.clock import show_time
from loan_desk.jobs.filing_loop import FilingLoop
from loan_desk.loanbook import rules
from loan_desk.loanbook.models import (
    CONDITIONS_NOT_MET,
    Actor,
    ChangeLine,
    ChangeSet,
    Decision,
    DecisionResult,
    LineDecision,
    Loan,
    Refused,
)
from loan_desk.ports import ApprovalBook, JobRun, LoanBook
from loan_desk.printable import printable

Ask = Callable[[str], str]
Say = Callable[[str], None]
WIDTH = 96


class ReviewStopped(Exception):
    """The approver left before deciding everything."""


def demo_job_id(loan_id: str) -> UUID:
    """The same for every demo run of a loan, so running it again repeats the job."""
    return uuid5(NAMESPACE_URL, f"loan-desk/demo/{loan_id}")


def field(name: str, value: object) -> str:
    return textwrap.fill(
        printable(value),
        width=WIDTH,
        initial_indent=f"    {name:<14}",
        subsequent_indent=" " * 18,
        break_long_words=False,
        break_on_hyphens=False,
    )


def quoted(quote: str) -> str:
    """In curly quotes, because the filings use straight ones inside."""
    return f"\N{LEFT DOUBLE QUOTATION MARK}{quote}\N{RIGHT DOUBLE QUOTATION MARK}"


def count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


# --- desk demo run ----------------------------------------------------------------------

STATES = {
    "pending": "waiting for a person",
    "decided": "already decided",
    "no_changes": "nothing to decide",
}


async def run_agent(loop: FilingLoop, analyst: Actor, loan_id: str, say: Say) -> None:
    gone_through = await loop.run(JobRun(analyst, demo_job_id(loan_id), loan_id))
    change_sets = gone_through.submitted
    say(f"The scripted agent went through {count(len(change_sets), 'filing')}:")
    for change_set in change_sets:
        changes = count(len(change_set.lines), "proposed change")
        state = STATES.get(change_set.status, change_set.status)
        say(f"  {printable(change_set.document_id):<18}{changes}, {state}")
    if any(change_set.status == "pending" for change_set in change_sets):
        say("Nothing is written until a person approves it: desk demo review --as NAME")


# --- desk demo review -------------------------------------------------------------------


Decide = Callable[[ChangeSet, Decision], Awaitable[DecisionResult]]
OfEndedJobs = Callable[[Sequence[ChangeSet]], Awaitable[Collection[UUID]]]


async def review(
    loan_book: ApprovalBook,
    decide: Decide,
    of_ended_jobs: OfEndedJobs,
    approver: Actor,
    loan_id: str,
    ask: Ask,
    say: Say,
    *,
    allows_self_approval: bool = False,
) -> None:
    """Show each proposal that can be decided on, oldest filing first, and send in the answers."""
    say(f"Reviewing as {printable(approver.name)}, who has signed in.")
    decided = 0
    # Read again every time: a decision can change what comes next.
    while waiting := await _still_open(loan_book, of_ended_jobs, loan_id):
        ready = [s for s in waiting if s.status == "pending" and not rules.needs_redo(s)]
        if not ready or ready[0].held_up_by:
            break
        change_set = ready[0]
        if change_set.proposed_by == approver.subject and not allows_self_approval:
            # The loan book refuses this too. Saying so now saves answering every line first.
            raise Refused(
                "self_approval",
                f"{approver.name} started the job that proposed this, so someone else has to "
                "review it.",
            )
        _show_proposal(change_set, len(ready), say)
        answers = tuple(_ask_about(line, ask, say) for line in change_set.lines)
        say("")
        say(_summary(change_set, answers))
        if not _is_yes(ask, f"Record this as {approver.name}? It can't be undone. [y/n] "):
            say("Not recorded. Here it is again.")
            continue
        assert change_set.payload_sha256 is not None  # every pending set has one
        try:
            result = await decide(
                change_set,
                Decision(
                    change_set_id=change_set.change_set_id,
                    payload_sha256=change_set.payload_sha256,
                    lines=answers,
                ),
            )
        except Refused as refused:
            if refused.code not in ("decision_incomplete", "out_of_order"):
                raise
            say(f"Refused: {printable(refused)} Decide this filing again.")
            continue
        decided += 1
        _show_result(change_set, result, say)
    say("")
    say(
        f"Done: {count(decided, 'filing')} decided. See the result: desk loan terms"
        if decided
        else "Nothing is waiting for a decision that you could make now."
        if waiting
        else "Nothing is waiting for a decision."
    )
    for change_set in waiting:
        say(f"  {printable(change_set.document_id)} {_why_not_now(change_set)}.")


async def _still_open(
    loan_book: ApprovalBook, of_ended_jobs: OfEndedJobs, loan_id: str
) -> Sequence[ChangeSet]:
    """Without what another job has settled, or what belongs to a job that has ended."""
    everything = await loan_book.get_change_sets(loan_id)
    settled, ended = rules.settled_filings(everything), await of_ended_jobs(everything)
    still_open = [
        s
        for s in rules.latest(everything)
        if (rules.is_undecided(s) or rules.needs_redo(s))
        and s.document_id not in settled
        and s.change_set_id not in ended
    ]
    return sorted(still_open, key=lambda s: s.document_order)


def _why_not_now(change_set: ChangeSet) -> str:
    if change_set.status == "decided":
        return "goes back to the agent, for what you rejected"
    if rules.needs_redo(change_set):
        return "goes back to the agent, because what it builds on has changed"
    if change_set.status == "expired":
        return "ran out. An approver can renew it in the browser"
    return f"waits until {printable(change_set.held_up_by[0])} is settled"


def _show_proposal(change_set: ChangeSet, waiting: int, say: Say) -> None:
    say("")
    say(
        f"== {printable(change_set.document_id)}: {count(len(change_set.lines), 'change')} "
        f"proposed by the agent for {printable(change_set.proposed_by_name)} "
        f"({count(waiting, 'filing')} waiting) =="
    )


def _ask_about(line: ChangeLine, ask: Ask, say: Say) -> LineDecision:
    say("")
    say(f"  {printable(line.term_label)}, {printable(line.facility_name)}")
    if line.new_facility_quote is not None:
        say(field("New facility", quoted(line.new_facility_quote)))
    say(field("Old value", _old_value(line)))
    say(field("New value", line.new_value))
    say(field("Effective", line.effective_from or "only once its conditions are met"))
    say(field(f"Sec. {printable(line.source_section)}", quoted(line.source_quote)))
    if line.quotes_deleted_text:
        say(field("", "This is deleted text: the filing strikes out words in it."))
    say(field("Agent says", line.agent_reason))
    question, choices = "  Approve or reject? [a/r, q to stop] ", ("a", "r")
    if line.is_conditional:
        question = "  Approve, reject, or never because its conditions won't be met? [a/r/n, q] "
        choices = ("a", "r", "n")
    answer = _choose(ask, question, choices)
    if answer == "n":
        return LineDecision(
            change_id=line.change_id, is_approved=False, reject_reason=CONDITIONS_NOT_MET
        )
    if answer == "r":
        while not (reason := printable(ask("  Why? "))):
            say("  A rejection needs a reason.")
        return LineDecision(change_id=line.change_id, is_approved=False, reject_reason=reason)
    return LineDecision(
        change_id=line.change_id,
        is_approved=True,
        effective_from=_ask_date(ask, say) if line.is_conditional else None,
    )


def _old_value(line: ChangeLine) -> str:
    old = "none yet" if line.old_value is None else str(line.old_value)
    note = {
        "pending": " (still waiting for a decision)",
        "out_of_date": " when proposed. That has changed since, so this line can't be written",
    }
    return old + note.get(line.old_value_status, "")


def _choose(ask: Ask, question: str, choices: tuple[str, ...]) -> str:
    while (answer := ask(question).strip().lower()) not in choices:
        if answer == "q":
            raise ReviewStopped
    return answer


def _is_yes(ask: Ask, question: str) -> bool:
    return _choose(ask, question, ("y", "n")) == "y"


def _ask_date(ask: Ask, say: Say) -> dt.date:
    while True:
        answer = ask("  Date the conditions were met (YYYY-MM-DD): ").strip()
        if answer.lower() == "q":
            raise ReviewStopped
        try:
            return dt.date.fromisoformat(answer)
        except ValueError:
            say("  Write the date like 2026-08-15.")


def _summary(change_set: ChangeSet, answers: tuple[LineDecision, ...]) -> str:
    approved = sum(answer.is_approved for answer in answers)
    dates = "".join(
        f" {printable(line.term_label)} changes on {answer.effective_from}."
        for line, answer in zip(change_set.lines, answers, strict=True)
        if answer.effective_from is not None
    )
    return f"{approved} approved, {len(answers) - approved} rejected.{dates}"


def _show_result(change_set: ChangeSet, result: DecisionResult, say: Say) -> None:
    statuses = [line.status for line in result.lines]
    say(
        f"Recorded for {printable(change_set.document_id)}: {statuses.count('applied')} written, "
        f"{statuses.count('rejected')} rejected."
    )
    labels = {line.change_id: line.term_label for line in change_set.lines}
    for line in result.lines:
        if line.status == "stale":
            say(
                f"  Not written: {printable(labels[line.change_id])}. It builds on a value that "
                "isn't the current one."
            )


# --- desk loan terms --------------------------------------------------------------------


async def show_terms(loan_book: LoanBook, loan: Loan, as_of: dt.date, say: Say) -> None:
    terms = await loan_book.get_terms(loan.loan_id, as_of)
    say(f"{printable(loan.borrower)}: {printable(loan.title)}")
    if not terms:
        say(f"No approved terms on {as_of}.")
        return
    say(f"Approved terms on {as_of}")
    for term in terms:
        say("")
        say(f"  {printable(term.term_label)}, {printable(term.facility_name)}")
        say(field("Value", term.value))
        say(field("In force", period(term.starts, term.ends)))
        typed = "" if term.approver_signed_in else " (a typed name, from before sign-in)"
        say(field("Approved", f"by {term.approved_by_name}{typed}, {show_time(term.approved_at)}"))
        say(field("Source", f"{term.document_id}, section {term.source_section}"))
        say(field("Quote", quoted(term.source_quote)))
        say(field("Trace", f"desk audit show --term-version {term.term_version_id}"))


def period(starts: dt.date, ends: dt.date | None) -> str:
    """``ends`` is the first day after it."""
    return f"from {starts}" if ends is None else f"{starts} to {ends - dt.timedelta(days=1)}"
