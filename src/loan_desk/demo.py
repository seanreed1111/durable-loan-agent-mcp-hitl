"""What the `desk demo` and `desk loan` commands show and ask in the terminal.

The rules live in the loan book. This file only puts its answers into words. Text that comes from
a filing goes through ``printable``, so it can't send control codes to the approver's terminal.
"""

import datetime as dt
import textwrap
import unicodedata
from collections.abc import Callable
from uuid import NAMESPACE_URL, UUID, uuid5

from loan_desk.clock import show_time
from loan_desk.loanbook.models import (
    Actor,
    ChangeLine,
    ChangeSet,
    Decision,
    DecisionResult,
    LineDecision,
    Loan,
    LoanTerm,
    Refused,
)
from loan_desk.ports import AgentRunner, LoanBook

Ask = Callable[[str], str]
Say = Callable[[str], None]
CLIENT_ID = "desk-cli"
WIDTH = 96


class ReviewStopped(Exception):
    """The approver left before deciding everything."""


def typed_actor(name: str) -> Actor:
    """Somebody who typed a name. Nothing checks it until phase 7 brings real sign-in."""
    return Actor(subject=f"typed:{name.casefold()}", name=name, client_id=CLIENT_ID)


def demo_job_id(loan_id: str) -> UUID:
    """The same for every demo run of a loan, so running it again repeats the job."""
    return uuid5(NAMESPACE_URL, f"loan-desk/demo/{loan_id}")


def printable(raw: object) -> str:
    """One line of visible text: no control codes and no invisible formatting characters."""
    visible = (
        " " if character.isspace() else character
        for character in str(raw)
        if character.isspace() or not unicodedata.category(character).startswith("C")
    )
    return " ".join("".join(visible).split())


def _field(name: str, value: object) -> str:
    return textwrap.fill(
        printable(value),
        width=WIDTH,
        initial_indent=f"    {name:<14}",
        subsequent_indent=" " * 18,
        break_long_words=False,
        break_on_hyphens=False,
    )


def _quoted(quote: str) -> str:
    """In curly quotes, because the filings use straight ones inside."""
    return f"\N{LEFT DOUBLE QUOTATION MARK}{quote}\N{RIGHT DOUBLE QUOTATION MARK}"


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


# --- desk demo run ----------------------------------------------------------------------

STATES = {
    "pending": "waiting for a person",
    "decided": "already decided",
    "no_changes": "nothing to decide",
}


async def run_agent(agent: AgentRunner, analyst: Actor, loan_id: str, say: Say) -> None:
    report = await agent.run(analyst, demo_job_id(loan_id), loan_id)
    say(f"The scripted agent went through {_count(len(report.change_sets), 'filing')}:")
    for change_set in report.change_sets:
        changes = _count(len(change_set.lines), "proposed change")
        state = STATES.get(change_set.status, change_set.status)
        say(f"  {printable(change_set.document_id):<18}{changes}, {state}")
    if any(change_set.status == "pending" for change_set in report.change_sets):
        say("Nothing is written until a person approves it: desk demo review --as NAME")


# --- desk demo review -------------------------------------------------------------------


async def review(
    loan_book: LoanBook,
    approver: Actor,
    loan_id: str,
    ask: Ask,
    say: Say,
    *,
    allows_self_approval: bool = False,
) -> None:
    """Show each pending proposal, oldest filing first, and send in what the approver decides."""
    say(f"Reviewing as {approver.name}. The name is typed, and nothing checks it yet.")
    decided = 0
    while pending := await loan_book.get_change_sets(loan_id, status="pending"):
        change_set = pending[0]  # read again every time: a decision can change what comes next
        if change_set.proposed_by == approver.subject and not allows_self_approval:
            # The loan book refuses this too. Saying so now saves answering every line first.
            raise Refused(
                "self_approval",
                f"{approver.name} started the job that proposed this, so someone else has to "
                "review it.",
            )
        _show_proposal(change_set, len(pending), say)
        answers = tuple(_ask_about(line, ask, say) for line in change_set.lines)
        say("")
        say(_summary(change_set, answers))
        if not _is_yes(ask, f"Record this as {approver.name}? It can't be undone. [y/n] "):
            say("Not recorded. Here it is again.")
            continue
        assert change_set.payload_sha256 is not None  # every pending set has one
        try:
            result = await loan_book.decide_change_set(
                approver,
                Decision(
                    change_set_id=change_set.change_set_id,
                    payload_sha256=change_set.payload_sha256,
                    lines=answers,
                ),
            )
        except Refused as refused:
            if refused.code != "out_of_order":
                raise
            say(f"Refused: {printable(refused)} Decide this filing again.")
            continue
        decided += 1
        _show_result(change_set, result, say)
    say("")
    say(
        f"Done: {_count(decided, 'filing')} decided. See the result: desk loan terms"
        if decided
        else "Nothing is waiting for a decision."
    )


def _show_proposal(change_set: ChangeSet, waiting: int, say: Say) -> None:
    say("")
    say(
        f"== {printable(change_set.document_id)}: {_count(len(change_set.lines), 'change')} "
        f"proposed by the agent for {printable(change_set.proposed_by_name)} "
        f"({_count(waiting, 'filing')} waiting) =="
    )


def _ask_about(line: ChangeLine, ask: Ask, say: Say) -> LineDecision:
    say("")
    say(f"  {printable(line.term_label)}, {printable(line.facility_name)}")
    if line.new_facility_quote is not None:
        say(_field("New facility", _quoted(line.new_facility_quote)))
    say(_field("Old value", _old_value(line)))
    say(_field("New value", line.new_value))
    say(_field("Effective", line.effective_from or "only once its conditions are met"))
    say(_field(f"Sec. {printable(line.source_section)}", _quoted(line.source_quote)))
    say(_field("Agent says", line.agent_reason))
    if _choose(ask, "  Approve or reject? [a/r, q to stop] ", ("a", "r")) == "r":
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
        say(_field("Value", term.value))
        say(_field("In force", _period(term)))
        say(_field("Approved", f"by {term.approved_by_name}, {show_time(term.approved_at)}"))
        say(_field("Source", f"{term.document_id}, section {term.source_section}"))
        say(_field("Quote", _quoted(term.source_quote)))
    say("")
    say("Approver names were typed. Nothing checks them until sign-in exists.")


def _period(term: LoanTerm) -> str:
    if term.ends is None:
        return f"from {term.starts}"
    return f"{term.starts} to {term.ends - dt.timedelta(days=1)}"
