"""Where a job stands, in words for the agent.

It goes into the message for each filing, and ``get_job_state`` gives it again. A new conversation
has nothing else to go by, so it has to hold what matters: which filings are done, what was
proposed, and what a person has said no to.
"""

from collections.abc import Mapping, Sequence

from loan_desk.loanbook import rules
from loan_desk.loanbook.models import CONDITIONS_NOT_MET, ChangeLine, ChangeSet
from loan_desk.mcp_servers.filing_text import harmless
from loan_desk.ports import Filing, JobRun, Step

MAX_LENGTH = 8_000  # characters, about 2,000 tokens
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


def render_job_state(
    filings: Sequence[Filing],
    steps: Sequence[Step],
    change_sets: Mapping[str, ChangeSet],
    current: str,
) -> str:
    """``change_sets`` are the job's own, by filing, without what was withdrawn.

    If it gets too long, the proposals of the oldest filings are left out first, and what a person
    rejected last.
    """
    by_id = {step.document_id: step for step in steps}
    parts = [
        _Part(filing, by_id.get(filing.document_id), change_sets.get(filing.document_id), current)
        for filing in filings
    ]
    text = ""
    for left_out in range(len(parts) + 1):
        lines = ["Where the job stands:"]
        for number, part in enumerate(parts):
            lines += part.lines(is_short=number < left_out)
        if left_out:
            lines.append("Some proposals are left out here. get_change_sets shows them.")
        text = "\n".join(lines)
        if len(text) <= MAX_LENGTH:
            return text
    end = "\n(cut off here)"
    return text[: MAX_LENGTH - len(end)] + end


def render_redo(run: JobRun, document_id: str, everything: Sequence[ChangeSet]) -> str | None:
    """What is left to do for a filing that was proposed before, by this job or by one that ended
    too early. None for a filing that nobody has decided on yet."""
    sets = sorted((s for s in everything if s.document_id == document_id), key=lambda s: s.revision)
    own = [s for s in sets if (s.job_id, s.proposed_by) == (run.job_id, run.actor.subject)]
    begun = [s for s in own if _leaves_something_to_do(s)]
    left_by_others = [s for s in rules.latest(sets) if s not in own and rules.needs_redo(s)]
    basis = begun[-1:] or left_by_others
    again = [
        line
        for s in basis
        for line in s.lines
        if line.status == "stale"
        or (line.status == "rejected" and not rules.is_rejected_for_good(s, line))
    ]
    alone: dict[tuple[str, str], str] = {}
    for s in sets:
        for line in s.lines:
            term = (line.term_key, line.facility_id)
            if line.status == "applied":
                alone[term] = "written"
            elif rules.is_rejected_for_good(s, line):
                alone[term] = "rejected for good"
    for s in basis:
        if s.status != "decided":
            good = [line for line in s.lines if line.status in ("pending", "withdrawn")]
            alone |= {(line.term_key, line.facility_id): "kept as it is" for line in good}
    if not again and not alone:
        return None
    lines = [DO_AGAIN, *(f"- {_words(line, _LONGEST_REASON_TO_ACT_ON)}" for line in again)]
    if not again:
        lines.append("- nothing that is known")
    if alone:
        lines += [
            LEAVE_ALONE,
            *(f"- {key} ({where}): {why}" for (key, where), why in alone.items()),
        ]
    return "\n".join(lines)


def _leaves_something_to_do(change_set: ChangeSet) -> bool:
    """Also true for one that was replaced by a draft that isn't submitted yet."""
    return rules.needs_redo(change_set) or (
        change_set.status == "withdrawn" and any(x.status == "stale" for x in change_set.lines)
    )


class _Part:
    """One filing."""

    def __init__(
        self, filing: Filing, step: Step | None, change_set: ChangeSet | None, current: str
    ) -> None:
        self._filing = filing
        self._step = step
        self._change_set = change_set
        self._is_current = filing.document_id == current

    def lines(self, *, is_short: bool) -> list[str]:
        lines = [f"- {self._filing.document_id}: {self._stands()}"]
        for line in self._change_set.lines if self._change_set else ():
            if line.status == "rejected" or not is_short:
                lines.append(f"    {_words(line)}")
        return lines

    def _stands(self) -> str:
        if self._step is None:
            return "settled by another job"
        if self._is_current:
            stands = "the one to work on now"
        else:
            stands = "done" if self._step.state == "done" else "not done yet"
        if self._change_set is not None:
            stands += f"; {_STANDS.get(self._change_set.status, self._change_set.status)}"
            if rules.needs_redo(self._change_set):
                stands += ", and part of it has to be done again"
        return stands


def _words(line: ChangeLine, longest_reason: int = _LONGEST_REASON) -> str:
    when = f"from {line.effective_from}" if line.effective_from else "once its conditions are met"
    said = f"{line.term_key} ({line.facility_id}): {line.new_value}, {when}"
    if line.status == "rejected":
        reason = " ".join((line.reject_reason or "no reason given").split())
        if reason == CONDITIONS_NOT_MET:
            reason = "its conditions won't be met"
        if len(reason) > longest_reason:
            reason = f"{reason[:longest_reason]}..."
        said += f". Rejected: {reason}"
    elif line.status == "stale":
        said += ". Out of date: what it builds on has changed"
    elif line.status != "pending":
        said += f". {line.status.capitalize()}"
    return harmless(" ".join(said.split()))
