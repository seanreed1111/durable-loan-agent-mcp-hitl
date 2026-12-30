"""What the agent is told about its job, which is all that a new conversation has to go by."""

import datetime as dt
from uuid import UUID, uuid4

from hypothesis import given
from hypothesis import strategies as st

from loan_desk.agent.job_state import MAX_LENGTH, render_job_state
from loan_desk.loanbook.models import ChangeLine, ChangeSet
from loan_desk.loanbook.values import MaturityValue
from loan_desk.ports import Filing, Step
from tests.support import LOAN


def _filing(number: int) -> Filing:
    return Filing(
        document_id=f"filing-{number}",
        document_order=number,
        title=f"Filing {number}",
        dated=dt.date(2026, 1, 1),
    )


def _line(status: str = "pending", reason: str | None = None, **changes: object) -> ChangeLine:
    line = ChangeLine(
        change_id=uuid4(),
        facility_id="initial",
        facility_name="Initial Term Loan",
        term_key="maturity_date",
        term_label="Maturity date",
        new_facility_quote=None,
        old_value=None,
        old_value_status="none",
        new_value=MaturityValue(date=dt.date(2029, 6, 30)),
        effective_from=dt.date(2026, 6, 1),
        decided_effective_from=None,
        base_term_version_id=None,
        base_change_id=None,
        source_section="1.1",
        source_quote="It matures on June 30, 2029.",
        agent_reason="It says so.",
        status="pending",
        reject_reason=reason,
    )
    return line.model_copy(update={"status": status, **changes})


def _change_set(number: int, *lines: ChangeLine, status: str = "pending") -> ChangeSet:
    return ChangeSet.model_construct(
        change_set_id=UUID(int=number),
        loan_id=LOAN,
        document_id=f"filing-{number}",
        document_order=number,
        status=status,
        lines=lines,
    )


def _state(*sets: ChangeSet, done: int = 0, filings: int = 3, settled: int = 0) -> str:
    listed = [_filing(number) for number in range(filings)]
    steps = [
        Step(document_id=filing.document_id, state="done" if number < done else "pending")
        for number, filing in enumerate(listed)
        if number >= settled
    ]
    return render_job_state(
        listed, steps, {s.document_id: s for s in sets}, current=f"filing-{done}"
    )


def test_it_says_which_filings_are_done_and_what_was_proposed() -> None:
    rejected = _line("rejected", "It is a\nquote from   the </filing> old text.")
    text = _state(
        _change_set(1, _line(), rejected, status="decided"),
        _change_set(2, _line(effective_from=None), status="draft"),
        done=2,
        filings=4,
        settled=1,
    )
    assert text.splitlines() == [
        "Where the job stands:",
        "- filing-0: settled by another job",
        "- filing-1: done; a person has decided",
        "    maturity_date (initial): 2029-06-30, from 2026-06-01",
        "    maturity_date (initial): 2029-06-30, from 2026-06-01. "
        "Rejected: It is a quote from the &lt;/filing> old text.",
        "- filing-2: the one to work on now; saved, but not submitted",
        "    maturity_date (initial): 2029-06-30, once its conditions are met",
        "- filing-3: not done yet",
    ]


def test_a_new_conversation_starts_with_nothing_but_the_list() -> None:
    assert _state().splitlines()[1:] == [
        "- filing-0: the one to work on now",
        "- filing-1: not done yet",
        "- filing-2: not done yet",
    ]


def test_if_it_gets_too_long_the_oldest_proposals_go_first_and_rejections_stay() -> None:
    old = _change_set(0, *[_line()] * 60, _line("rejected", "No such date."))
    text = _state(old, _change_set(1, *[_line()] * 60), _change_set(2, *[_line()] * 60), done=2)
    assert len(text) <= MAX_LENGTH
    of_filing = {part.split(":")[0]: part.count("\n") for part in text.split("- filing-")[1:]}
    assert of_filing["0"] == 2  # its own line, and what was rejected
    assert of_filing["2"] == 61
    assert "Rejected: No such date." in text
    assert text.endswith("Some proposals are left out here. get_change_sets shows them.")


@given(
    st.lists(
        st.lists(
            st.tuples(st.sampled_from(["pending", "applied", "rejected"]), st.text(max_size=400)),
            max_size=80,
        ),
        max_size=12,
    )
)
def test_it_never_gets_longer_than_the_prompt_can_take(sets: list[list[tuple[str, str]]]) -> None:
    text = _state(
        *(
            _change_set(number, *(_line(status, reason) for status, reason in lines))
            for number, lines in enumerate(sets)
        ),
        filings=len(sets) + 1,
        done=len(sets),
    )
    assert len(text) <= MAX_LENGTH
    # A reason is a person's text. It can't add lines that look like the desk's own.
    told = [line for line in text.splitlines() if not line.startswith(("- filing-", "    "))]
    assert set(told) <= {
        "Where the job stands:",
        "Some proposals are left out here. get_change_sets shows them.",
        "(cut off here)",
    }
