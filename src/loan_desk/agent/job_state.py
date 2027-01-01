"""Where a job stands, in words for the agent.

It goes into the message for each filing, and ``get_job_state`` gives it again. So does the program
itself when a conversation was shortened. A new conversation has nothing else to go by, so it has to
hold what matters: which filings are done, what was proposed, what a person has said no to, what
people have answered, and what the agent has noted. Answers about the same loan from earlier jobs
count as well. Notes are only those of this job.
"""

import datetime as dt
from collections.abc import Collection, Mapping, Sequence
from uuid import UUID

from loan_desk.agent.memory import Note, render_notes
from loan_desk.clock import EASTERN
from loan_desk.jobs.questions import (
    HAVE_IT,
    HAVE_IT_NOT,
    Form,
    Passage,
    chosen_facility,
    chosen_passage,
)
from loan_desk.loanbook import rules
from loan_desk.loanbook.models import CONDITIONS_NOT_MET, ChangeLine, ChangeSet
from loan_desk.loanbook.values import TermValue
from loan_desk.mcp_servers.filing_text import harmless
from loan_desk.ports import Filing, JobRun, Step

MAX_LENGTH = 8_000  # characters, about 2,000 tokens
SHORTEST_MAX_LENGTH = 4_300  # with room for the longest answer there can be
_ROOM_FOR_ANSWERS = 4_500  # of MAX_LENGTH, and as much more as the filings don't need
_ROOM_FOR_NOTES = 1_500  # of MAX_LENGTH, and as much more as nothing else needs
_LONGEST_VALUE = 400
_LONGEST_WORDS_SHOWN = 800  # of a quote or a note, which grow where they have a < in them
_LONGEST_REASON = 200
_LONGEST_REASON_TO_ACT_ON = 2_000  # as long as a person can write one

_STANDS = {
    "draft": "saved, but not submitted",
    "pending": "submitted, and waits for a person",
    "decided": "a person has decided",
    "expired": "submitted, and ran out before a person decided",
    "no_changes": "it changes no tracked term",
}
DO_AGAIN = "To do again:"
LEAVE_ALONE = "Not to propose again:"
ANSWERS = "What people have answered about this loan:"


def render_job_state(
    filings: Sequence[Filing],
    steps: Sequence[Step],
    change_sets: Mapping[str, ChangeSet],
    current: str,
    forms: Sequence[Form] = (),
    notes: Sequence[Note] = (),
    *,
    max_length: int = MAX_LENGTH,
) -> str:
    """``change_sets`` are the job's own, by filing, without what was withdrawn. ``forms`` are its
    open questions and all answers about the loan.

    If it gets too long, most of the notes are left out first, then the proposals of the oldest
    filings, then the rest of the notes, and what a person rejected last. The list of filings
    itself always stays. Answers get their room before any note does. Of answers and notes, those
    about the current filing go in first, and then the newest.

    ``max_length`` has to be at least SHORTEST_MAX_LENGTH, or the longest answer doesn't fit.
    """
    asked = {form.document_id for form in forms if form.state == "open"}
    shorter_and_shorter = _filings(filings, steps, change_sets, current, asked)
    in_full, with_all_rejected = shorter_and_shorter[0], shorter_and_shorter[len(filings)]
    room_for_answers = max(_ROOM_FOR_ANSWERS * max_length // MAX_LENGTH, max_length - len(in_full))
    answered = [form for form in forms if form.state == "answered"]
    answers = _render_answers(answered, current, room_for_answers)
    room = max_length - len(answers)
    at_least = min(_ROOM_FOR_NOTES * max_length // MAX_LENGTH, room - len(with_all_rejected))
    noted = render_notes(notes, current, max(at_least, room - len(in_full)))
    room -= len(noted)
    told = next((text for text in shorter_and_shorter if len(text) <= room), None)
    if told is None:
        end = "\n(cut off here)"
        told = shorter_and_shorter[-1][: room - len(end)] + end
    return told + answers + noted


def _filings(
    filings: Sequence[Filing],
    steps: Sequence[Step],
    change_sets: Mapping[str, ChangeSet],
    current: str,
    asked: Collection[str],
) -> Sequence[str]:
    """In full, and then shorter and shorter. First the proposals of one filing after the other are
    left out, but for what a person rejected, and then that as well."""
    by_id = {step.document_id: step for step in steps}
    parts = [
        _Part(
            filing,
            by_id.get(filing.document_id),
            change_sets.get(filing.document_id),
            current,
            is_asked=filing.document_id in asked,
        )
        for filing in filings
    ]
    texts: list[str] = []
    for left_out in range(2 * len(parts) + 1):
        lines = ["Where the job stands:"]
        for number, part in enumerate(parts):
            lines += part.lines(
                is_short=number < left_out, is_shortest=number < left_out - len(parts)
            )
        if left_out:
            lines.append("Some proposals are left out here. get_change_sets shows them.")
        texts.append("\n".join(lines))
    return texts


def _render_answers(answered: Sequence[Form], current: str, room: int) -> str:
    if not answered:
        return ""
    newest_first = sorted(
        answered, key=lambda f: (f.document_id == current, f.answered_at), reverse=True
    )
    room -= len(f"\n\n{ANSWERS}\n- 1000000 older answers are left out.")
    shown: dict[UUID, str] = {}
    for form in newest_first:
        words = render_answer(form)
        if len(words) + 1 > room:
            break
        room -= len(words) + 1
        shown[form.form_id] = words
    lines = ["", "", ANSWERS, *(shown[f.form_id] for f in answered if f.form_id in shown)]
    if left_out := len(answered) - len(shown):
        lines.append(f"- {left_out} older answers are left out.")
    return "\n".join(lines)


def render_answer(form: Form) -> str:
    """One question and its answer, in one line. The quote stays marked as a filing's words."""
    assert form.answer is not None and form.answered_at is not None
    said = f"- {form.document_id}, {form.kind}, answered on {_day(form.answered_at)}: "
    if passage := chosen_passage(form):
        said += f"go by this one. {_quote(passage)}"
    elif facility := chosen_facility(form):
        then = ", which was only proposed then" if facility.is_proposed else ""
        said += f"it is the facility {facility.facility_id}{then}. {_quote(form.passages[0])}"
    elif form.answer.choice in (HAVE_IT, HAVE_IT_NOT):
        have = "have" if form.answer.choice == HAVE_IT else "don't have"
        said += (
            f"we {have} the document that this mentions. {_quote(form.passages[0])} If it is among "
            "the filings by now, go by it. If not, don't guess what it says: leave out only what "
            "hangs on it, and submit the rest."
        )
    else:
        said += f"none of these. {' '.join(_quote(passage) for passage in form.passages[:1])}"
    if form.answer.note:
        said += f" The person's note: {_short(form.answer.note)}"
    return f"{said} (answer {form.answer.choice})"


def _day(moment: dt.datetime) -> str:
    return f"{moment.astimezone(EASTERN):%Y-%m-%d}"


def _quote(passage: Passage) -> str:
    return (
        f"Section {_short(passage.section_id, 200)} of {passage.document_id}: "
        f"<filing>{_short(passage.quote)}</filing>"
    )


def _short(words: str, longest: int = _LONGEST_WORDS_SHOWN) -> str:
    line = harmless(" ".join(words.split()))
    return line if len(line) <= longest else f"{line[:longest]}..."


def render_redo(
    run: JobRun,
    document_id: str,
    everything: Sequence[ChangeSet],
    longest_reason: int = _LONGEST_REASON_TO_ACT_ON,
) -> str | None:
    """What is left to do for a filing that was proposed before, by this job or by one that ended
    too early. None for a filing that nobody has decided on yet, which is gone through as a whole.

    What another job proposed and nobody decided on doesn't count: it will be taken back, so this
    job has to propose it itself.
    """
    sets = sorted(
        (s for s in everything if s.document_id == document_id), key=lambda s: s.change_set_id
    )
    own = [s for s in sets if (s.job_id, s.proposed_by) == (run.job_id, run.actor.subject)]
    now = next(iter(rules.latest(own)), None)
    if now is not None and now.status == "draft":  # begun already, in place of one of these
        basis = [s for s in own if _was_to_be_done_again(s)][-1:]
    else:
        basis = [now] if now is not None and rules.needs_redo(now) else []
    basis = basis or [s for s in sets if s.status == "decided" and s.redo_status == "open"]
    alone: dict[tuple[str, str], str] = {}
    for s in sets:
        for line in s.lines:
            if line.status == "applied":
                alone[_term(line)] = "written"
            elif rules.is_rejected_for_good(s, line):
                alone[_term(line)] = "rejected for good"
    again = {
        _term(line): line
        for s in basis
        for line in s.lines
        if line.status in ("stale", "rejected") and _term(line) not in alone
    }
    if not again and not alone:  # a first draft may be there, from a run that was cut off
        return None
    if now is not None and now.status in ("draft", "pending", "expired"):
        for line in now.lines:
            if line.status == "pending" and _term(line) not in again:
                alone[_term(line)] = "kept as it is"
    lines = [
        DO_AGAIN,
        *(f"- {_words(line, longest_reason)}" for line in again.values()),
    ]
    if not again:
        lines.append("- nothing that is known")
    if alone:
        lines += [
            LEAVE_ALONE,
            *(f"- {key} ({where}): {why}" for (key, where), why in alone.items()),
        ]
    return "\n".join(lines)


def _term(line: ChangeLine) -> tuple[str, str]:
    return line.term_key, line.facility_id


def _was_to_be_done_again(change_set: ChangeSet) -> bool:
    """Also true for one that was replaced, which left its stale lines behind."""
    return rules.needs_redo(change_set) or (
        change_set.status == "withdrawn" and any(x.status == "stale" for x in change_set.lines)
    )


class _Part:
    """One filing."""

    def __init__(
        self,
        filing: Filing,
        step: Step | None,
        change_set: ChangeSet | None,
        current: str,
        *,
        is_asked: bool = False,
    ) -> None:
        self._filing = filing
        self._step = step
        self._change_set = change_set
        self._is_current = filing.document_id == current
        self._is_asked = is_asked

    def lines(self, *, is_short: bool, is_shortest: bool) -> list[str]:
        lines = [f"- {self._filing.document_id}: {self._stands()}"]
        if is_shortest:
            return lines
        for line in self._change_set.lines if self._change_set else ():
            if line.status == "rejected" or not is_short:
                lines.append(f"    {_words(line)}")
        return lines

    def _stands(self) -> str:
        if self._step is None:
            return "settled by another job"
        if self._is_current:
            stands = "the one to work on now"
            if self._is_asked:
                stands += ", and it waits for a person's answer"
        elif self._is_asked:
            stands = "waits for a person's answer, so nothing is known about its changes yet"
        else:
            stands = "done" if self._step.state == "done" else "not done yet"
        if self._change_set is not None:
            stands += f"; {_STANDS.get(self._change_set.status, self._change_set.status)}"
            if rules.needs_redo(self._change_set):
                stands += ", and part of it has to be done again"
        return stands


def render_value(value: TermValue) -> str:
    """It can hold words of the filing, or words that a filing has got the agent to write."""
    return f"<value>{_short(str(value), _LONGEST_VALUE)}</value>"


def _words(line: ChangeLine, longest_reason: int = _LONGEST_REASON) -> str:
    """What is proposed, in one line. Only a person's reason can be in it outside a tag."""
    when = f"from {line.effective_from}" if line.effective_from else "once its conditions are met"
    said = f"{line.term_key} ({line.facility_id}): {render_value(line.new_value)}, {when}"
    if line.status == "rejected":
        reason = " ".join((line.reject_reason or "no reason given").split())
        if reason == CONDITIONS_NOT_MET:
            reason = "its conditions won't be met"
        if len(reason) > longest_reason:
            reason = f"{reason[:longest_reason]}..."
        said += f". Rejected: {harmless(reason)}"
    elif line.status == "stale":
        said += ". Out of date: what it builds on has changed"
    elif line.status != "pending":
        said += f". {line.status.capitalize()}"
    return said
