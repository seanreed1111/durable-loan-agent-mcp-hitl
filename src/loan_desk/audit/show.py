"""What the `desk audit` commands show in the terminal. Names in the log can come from a filing, or
from a model that was led astray, so everything goes through ``printable``."""

from collections.abc import Callable, Sequence
from uuid import UUID

from loan_desk.audit.trace import AuditProblem, LoggedCall, TermTrace
from loan_desk.audit.verify import BEFORE_THE_FIRST, Checked
from loan_desk.clock import show_time
from loan_desk.demo import count, field, period, quoted
from loan_desk.loanbook.models import Refused
from loan_desk.printable import printable

Say = Callable[[str], None]


def _name(name: str, subject: str) -> str:
    return f"{name} (a typed name, from before sign-in)" if subject.startswith("typed:") else name


def _who(call: LoggedCall) -> str:
    return f"{call.actor_name or 'the terminal'} through {call.client_id}"


def _when(call: LoggedCall) -> str:
    return f"{show_time(call.at)} (row {call.event_id})"


def show_calls(job_id: UUID, calls: Sequence[LoggedCall], say: Say) -> None:
    if not calls:
        raise Refused("not_found", f"The audit log has no call for job {job_id}.")
    say(f"Job {job_id}: {count(len(calls), 'call')}, oldest first")
    for call in calls:
        about = ", ".join(
            f"{name} {value}"
            for name, value in call.subject_ids.items()
            if isinstance(value, str) and name not in ("payload_sha256", "decided_at")
        )
        say("")
        say(f"  {call.event_id}  {printable(call.server)}.{printable(call.tool)}: {call.outcome}")
        say(field("When", show_time(call.at)))
        say(field("Who", _who(call)))
        if about:
            say(field("About", about))
        if call.tool_use_id:
            say(field("Tool call", call.tool_use_id))


def show_trace(trace: TermTrace, say: Say) -> None:
    """From the value in the database back to the words in the filing and the two people."""
    line, proposal = trace.line, trace.proposal
    say(f"Term version {trace.term_version_id} of {printable(trace.loan_id)}")
    say("")
    say(f"  {printable(trace.term_label)}, {printable(trace.facility_name)}")
    say(field("Value", trace.value))
    say(field("In force", period(trace.starts, trace.ends)))
    say("")
    say("  Where it comes from")
    title = f" ({trace.document_title})" if trace.document_title else ""
    say(field("Filing", f"{proposal.document_id}{title}"))
    say(field("Section", line.source_section))
    deleted = " These words are struck out there." if line.quotes_deleted_text else ""
    say(field("Quote", quoted(line.source_quote) + deleted))
    say("")
    say("  Who proposed it")
    proposer = _name(proposal.proposed_by_name, proposal.proposed_by)
    say(field("Person", f"{proposer}, whose job the agent worked on"))
    say(field("Job", proposal.job_id))
    say(field("Proposal", f"{proposal.change_set_id}, revision {proposal.revision}"))
    say(field("Reason", line.agent_reason))
    sent = trace.submission
    say(field("Sent in", f"{_who(sent)}, {_when(sent)}" if sent else "not in the audit log"))
    say("")
    say("  Who approved it")
    approver = _name(trace.approved_by_name, trace.approved_by)
    say(field("Person", f"{approver}, {show_time(trace.approved_at)}"))
    approval = trace.approval
    say(field("Logged", f"{_who(approval)}, {_when(approval)}" if approval else "no"))
    say("")
    if problems := trace.problems:
        for problem in problems:
            say(problem)
        raise AuditProblem(
            "this value or its proposal was written or changed without the loan book's server."
        )
    if trace.is_from_before_hashes:
        say("This was sent in or approved before phase 11, when the log had no hash of the")
        say("proposal yet. So a change to the quote or the reason since then wouldn't show.")
    say("`desk audit verify` checks that the log itself is unchanged.")


def show_check(checked: Checked, expected_last: str | None, say: Say) -> None:
    for problem in checked.problems:
        say(problem)
    if more := checked.problem_count - len(checked.problems):
        say(f"And {count(more, 'more problem')}.")
    if not checked.is_intact:
        raise AuditProblem("the audit log was changed. The lines above say where.")
    if expected_last is not None and checked.rows_since_expected is None:
        raise AuditProblem(
            f"the hash {expected_last} isn't in the audit log. What is there fits together, so the "
            "end was cut off, or all of it was written again."
        )
    say(f"The audit log is intact: {count(checked.rows, 'row')}, each one following on the last.")
    if checked.rows_before_chain:
        say(
            f"The first {checked.rows_before_chain} are from before phase 11 and got their hashes "
            "at the update, so this can't say what happened to them before that."
        )
    if expected_last is None:
        say("This can't see if the end was cut off. For that, give the last hash from an earlier")
        say("look: desk audit verify --expect-last-hash HASH")
    elif checked.rows_since_expected:
        say(
            f"The hash you gave is still there, with {count(checked.rows_since_expected, 'row')} "
            "since."
        )
    elif expected_last != BEFORE_THE_FIRST:
        say("The hash you gave is still the last one.")
    say(f"Last hash: {checked.last_sha256}")
