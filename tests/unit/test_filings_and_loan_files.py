import datetime as dt
from pathlib import Path

import pytest
from pydantic import ValidationError

from loan_desk.agent.scripted import read_script
from loan_desk.filings.html_files import HtmlFileFilings
from loan_desk.loan_file import FilingFile, LoanFile, read_loan_file
from tests.contracts import check_filing_store
from tests.support import LOAN, TINY_LOAN_SCRIPT, tiny_loan


def _store_with(tmp_path: Path, html: str) -> HtmlFileFilings:
    path = tmp_path / "filing.htm"
    path.write_text(html)
    filing = FilingFile(document_id="one", title="One", dated=dt.date(2026, 1, 1), path=path)
    return HtmlFileFilings(tiny_loan().model_copy(update={"filings": (filing,)}))


async def test_html_files_keep_the_filing_store_contract() -> None:
    await check_filing_store(HtmlFileFilings(tiny_loan()), LOAN)


async def test_sections_are_split_at_headings_and_joined_across_lines(tmp_path: Path) -> None:
    store = _store_with(
        tmp_path, "<p>Preamble</p><h2 id='1'>One\n &amp; only</h2><p>Some\n   text.</p><p>More.</p>"
    )
    (section,) = await store.list_sections(LOAN, "one")
    assert (section.section_id, section.heading) == ("1", "One & only")
    assert section.text == "Some text. More."


@pytest.mark.parametrize(
    "html",
    ["<s>old</s>", "<del>old</del>", "<span style='text-decoration:line-through'>old</span>"],
)
async def test_deleted_text_is_refused_for_now(tmp_path: Path, html: str) -> None:
    store = _store_with(tmp_path, f"<h2 id='1'>One</h2><p>{html}new</p>")
    with pytest.raises(ValueError, match="deleted text"):
        await store.list_sections(LOAN, "one")


async def test_a_section_needs_an_id(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no id"):
        await _store_with(tmp_path, "<h2>One</h2>").list_sections(LOAN, "one")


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
