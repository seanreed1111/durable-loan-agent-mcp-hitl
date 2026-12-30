from typing import Any
from uuid import UUID

from loan_desk.agent.prompts import filing_prompt
from loan_desk.agent.scripted import ScriptedModel, read_script
from loan_desk.agent.scripted_api import Block
from loan_desk.ports import Filing, FilingTask, JobRun, Session
from tests.support import ALICE, LOAN, TINY_LOAN_SCRIPT, tiny_loan


def _prompt(number: int) -> dict[str, Any]:
    filing = tiny_loan().filings[number]
    text = filing_prompt(
        FilingTask(
            JobRun(ALICE, UUID(int=1), LOAN),
            Filing(
                document_id=filing.document_id,
                document_order=number,
                title=filing.title,
                dated=filing.dated,
            ),
            Session(UUID(int=2), is_resumed=False),
            job_state="Where the job stands: nothing is done yet.",
        )
    )
    return {"role": "user", "content": text}


def _talk(messages: list[dict[str, Any]], *, fails_at: str = "") -> list[Block]:
    """Go on until the model stops calling tools. Returns everything it said."""
    model, said = ScriptedModel(read_script(TINY_LOAN_SCRIPT)), []
    while True:
        (block,) = model({"messages": messages})
        said.append(block)
        messages.append({"role": "assistant", "content": [block]})
        if block["type"] == "text":
            return said
        failed = block["name"] == fails_at
        result = {"type": "tool_result", "content": "no", "is_error": failed}
        messages.append({"role": "user", "content": [result]})


def _names(said: list[Block]) -> list[str]:
    return [block["name"].split("__")[-1] for block in said if block["type"] == "tool_use"]


def test_it_reads_before_it_proposes() -> None:
    messages = [_prompt(0)]
    assert _names(_talk(messages)) == [
        "list_term_definitions",
        "get_outline",
        "read_section",
        "read_section",
        "get_terms",
        "propose_changes",
        "submit_change_set",
        "finish_filing",
    ]
    messages.append(_prompt(1))
    assert _names(_talk(messages))[0] == "get_outline"  # it knows the terms by now


def test_it_stops_when_a_tool_fails() -> None:
    said = _talk([_prompt(0)], fails_at="mcp__loanbook__propose_changes")
    assert "submit_change_set" not in _names(said)
    assert said[-1]["text"] == "I can't go on. A tool answered: no"


def test_it_says_so_when_the_script_doesnt_know_the_filing() -> None:
    prompt = {"role": "user", "content": f"Loan: {LOAN}\nFiling: amendment-9\nDated: 2027-01-01"}
    assert "nothing for amendment-9" in _talk([prompt])[-1]["text"]
