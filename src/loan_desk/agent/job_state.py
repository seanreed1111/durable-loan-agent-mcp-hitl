"""Where a job stands, in words for the agent.

It goes into the message for each filing, and ``get_job_state`` gives it again. A new conversation
has nothing else to go by, so it has to hold what matters: which filings are done, what was
proposed, and what a person has said no to.
"""

from collections.abc import Mapping, Sequence

from loan_desk.loanbook.models import ChangeLine, ChangeSet
from loan_desk.mcp_servers.filing_text import harmless
from loan_desk.ports import Filing, Step

MAX_LENGTH = 8_000  # characters, about 2,000 tokens
_LONGEST_REASON = 200

_STANDS = {
    "draft": "saved, but not submitted",
    "pending": "submitted, and waits for a person",
    "decided": "a person has decided",
    "no_changes": "it changes no tracked term",
}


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
            return "settled before this job"
        if self._is_current:
            stands = "the one to work on now"
        else:
            stands = "done" if self._step.state == "done" else "not done yet"
        if self._change_set is not None:
            stands += f"; {_STANDS.get(self._change_set.status, self._change_set.status)}"
        return stands


def _words(line: ChangeLine) -> str:
    when = f"from {line.effective_from}" if line.effective_from else "once its conditions are met"
    said = f"{line.term_key} ({line.facility_id}): {line.new_value}, {when}"
    if line.status == "rejected":
        reason = " ".join((line.reject_reason or "no reason given").split())
        if len(reason) > _LONGEST_REASON:
            reason = f"{reason[:_LONGEST_REASON]}..."
        said += f". Rejected: {reason}"
    elif line.status != "pending":
        said += f". {line.status.capitalize()}"
    return harmless(" ".join(said.split()))
