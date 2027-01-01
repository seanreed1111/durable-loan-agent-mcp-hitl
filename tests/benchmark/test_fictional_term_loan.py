"""The script of the scripted agent, held against the dataset's own answers. Needs only the data."""

import pytest

from benchmarks.fictional_loan import read_answers, read_loan, read_loan_script
from loan_desk.filings.load import read_filings

pytestmark = pytest.mark.benchmark


def test_the_script_says_what_the_answers_say() -> None:
    loan = read_loan()
    answers, script = read_answers(loan), read_loan_script()
    names = [filing.document_id for filing in loan.filings]
    assert [filing.document_id for filing in script.filings] == names == list(answers)
    for filing in script.filings:
        said = {
            (line.facility_id, line.term_key): (
                line.new_value,
                str(line.effective_from) if line.effective_from else None,
                line.source_section,
                line.source_quote,
            )
            for line in filing.lines
        }
        wanted = {
            (change.facility_id, change.term_key): (
                change.after,
                change.effective_from,
                change.source.partition("#")[2],
                change.quote,
            )
            for change in answers[filing.document_id].changes
        }
        assert said == wanted
    assert sum(len(answer.changes) for answer in answers.values()) == 25


def test_the_filings_can_be_read() -> None:
    assert [len(filing.sections) for filing in read_filings(read_loan())] == [
        8, 4, 4, 4, 3, 4, 3, 3, 3, 4, 3, 4, 3,
    ]  # fmt: skip
