from pathlib import Path

import pytest
from pydantic import ValidationError

from loan_desk.agent.scripted import read_script
from loan_desk.loan_file import LoanFile, read_loan_file
from tests.support import TINY_LOAN_SCRIPT, tiny_loan


def test_the_script_covers_every_filing_of_the_tiny_loan() -> None:
    script = read_script(TINY_LOAN_SCRIPT)
    assert [f.document_id for f in script.filings] == [f.document_id for f in tiny_loan().filings]


@pytest.mark.parametrize(
    ("group", "field"),
    [("facilities", "facility_id"), ("terms", "term_key"), ("filings", "document_id")],
)
def test_a_loan_file_cant_use_an_id_twice(group: str, field: str) -> None:
    raw = tiny_loan().model_dump()
    raw[group] = [*raw[group], raw[group][0]]
    with pytest.raises(ValidationError, match="used twice"):
        LoanFile.model_validate(raw)


def test_the_id_for_the_whole_loan_is_reserved() -> None:
    raw = tiny_loan().model_dump()
    raw["facilities"] = [{"facility_id": "all", "name": "Mine"}]
    with pytest.raises(ValidationError, match="reserved"):
        LoanFile.model_validate(raw)


def test_a_loan_file_cant_hold_loan_terms(tmp_path: Path) -> None:
    source = (Path(__file__).parents[2] / "loans" / "tiny-loan.toml").read_text()
    path = tmp_path / "loan.toml"
    path.write_text(source + "\n[[term_versions]]\nterm_key = 'maturity_date'\n")
    with pytest.raises(ValidationError, match="term_versions"):
        read_loan_file(path)
