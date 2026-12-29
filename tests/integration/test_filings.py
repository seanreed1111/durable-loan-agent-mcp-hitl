"""Filings in Postgres: loading them, and what the loan book then accepts as a quote."""

import datetime as dt
from pathlib import Path

import pytest

from loan_desk.filings import load
from loan_desk.filings.load import load_filings, read_filings
from loan_desk.filings.parsing import ParsedFiling, UnreadableFiling, parse_filing
from loan_desk.loan_file import FilingFile, LoanFile
from loan_desk.loanbook.models import ProposedLine, Refused
from loan_desk.loanbook.seed import SeedConflict
from loan_desk.loanbook.values import MaturityValue
from tests.integration.conftest import Desk
from tests.support import ALICE, LOAN, ROOT, tiny_loan

pytestmark = pytest.mark.integration

REDLINE = ROOT / "tests" / "fixtures" / "parser" / "redline.htm"


def _with_redline(path: Path = REDLINE) -> LoanFile:
    redline = FilingFile(
        document_id="redline", title="Redline", dated=dt.date(2026, 7, 1), path=path
    )
    loan_file = tiny_loan()
    return loan_file.model_copy(update={"filings": (*loan_file.filings, redline)})


async def _content(desk: Desk) -> list[dict[str, object]]:
    return [
        dict(row)
        for table, order in (
            ("documents", "document_order"),
            ("sections", "document_id, section_order"),
            ("blocks", "document_id, block_no"),
        )
        for row in await desk.rows(f"SELECT * FROM filings.{table} ORDER BY {order}")
    ]


async def test_loading_twice_changes_nothing(desk: Desk) -> None:
    before, events = await _content(desk), await desk.count("audit.events")
    outcomes = await load_filings(desk.owner, LOAN, read_filings(tiny_loan()))
    assert set(outcomes.values()) == {"unchanged"}
    assert await _content(desk) == before
    assert await desk.count("audit.events") == events


async def test_a_redline_is_stored_with_its_marks(desk: Desk) -> None:
    outcomes = await load_filings(desk.owner, LOAN, read_filings(_with_redline()))
    assert outcomes["redline"] == "added"
    first, second = await desk.filings.list_sections(LOAN, "redline")
    assert (first.section_id, second.section_id) == ("1.2", "3.2")
    assert second.heading == "3.2 SOFR Provisions"
    assert second.text == "3.2 SOFR Provisions\nApplicable Margin: 7.00% per annum."

    (block,) = await desk.rows(
        "SELECT runs, full_text FROM filings.blocks WHERE section_id = '3.2' AND block_no = 2"
    )
    assert block["full_text"] == "3.2 LIBORSOFR Provisions"
    assert block["runs"][1] == {"mark": "deleted", "text": "LIBOR"}
    (section,) = await desk.rows(
        "SELECT current_length FROM filings.sections WHERE section_id = '3.2'"
    )
    assert section["current_length"] == len(second.text) - 1  # the line break between blocks


async def test_search_finds_current_words_only(desk: Desk) -> None:
    await load_filings(desk.owner, LOAN, read_filings(_with_redline()))
    query = (
        "SELECT section_id FROM filings.blocks "
        "WHERE document_id = 'redline' AND current_search @@ plainto_tsquery('english', :words)"
    )
    assert [row["section_id"] for row in await desk.rows(query, words="sofr provision")] == ["3.2"]
    assert await desk.rows(query, words="8.75%") == []
    assert await desk.rows(query, words="fifth anniversary") == []


async def test_a_deleted_term_cant_be_quoted(desk: Desk) -> None:
    await load_filings(desk.owner, LOAN, read_filings(_with_redline()))

    async def propose(quote: str) -> None:
        line = ProposedLine(
            facility_id="initial",
            term_key="maturity_date",
            new_value=MaturityValue(kind="maturity", date=dt.date(2028, 9, 18)),
            effective_from=dt.date(2026, 7, 1),
            source_section="1.2",
            source_quote=quote,
            agent_reason="A test.",
        )
        await desk.loan_book.propose_changes(ALICE, desk.job_id, LOAN, "redline", [line])

    for quote in (
        "the fifth anniversary of the Closing Date",
        "Closing Datewith respect to all Loans, September 18, 2028",
    ):
        with pytest.raises(Refused, match="word for word"):
            await propose(quote)
    await propose("shall mean with respect to all Loans, September 18, 2028.")


async def test_a_different_file_under_the_same_id_is_refused(desk: Desk, tmp_path: Path) -> None:
    await load_filings(desk.owner, LOAN, read_filings(_with_redline()))
    before = await _content(desk)
    changed = tmp_path / "redline.htm"
    changed.write_bytes(REDLINE.read_bytes().replace(b"7.00%", b"9.00%"))
    loan_file = _with_redline()
    for other in (
        _with_redline(changed),
        loan_file.model_copy(update={"filings": loan_file.filings[::-1]}),
        loan_file.model_copy(update={"filings": loan_file.filings[1:]}),
    ):
        with pytest.raises(SeedConflict, match="No filing was changed"):
            await load_filings(desk.owner, LOAN, read_filings(other))
    assert await _content(desk) == before


async def test_a_new_filing_cant_take_the_place_of_another(desk: Desk) -> None:
    filing = read_filings(_with_redline())[-1].model_copy(update={"document_order": 0})
    with pytest.raises(SeedConflict, match="another filing in its place"):
        await load_filings(desk.owner, LOAN, [filing])


async def test_a_newer_parser_replaces_what_an_older_one_saved(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    after = await _content(desk)

    def older_parser(html: bytes) -> ParsedFiling:
        filing = parse_filing(html)
        return filing.model_copy(update={"blocks": filing.blocks[:-1]})

    with monkeypatch.context() as patch:
        patch.setattr(load, "parse_filing", older_parser)
        older = read_filings(tiny_loan())
    assert set((await load_filings(desk.owner, LOAN, older)).values()) == {"read_again"}
    assert await desk.count("filings.blocks") == 25 - 3
    outcomes = await load_filings(desk.owner, LOAN, read_filings(tiny_loan()))
    assert set(outcomes.values()) == {"read_again"}

    def without_time(rows: list[dict[str, object]]) -> list[dict[str, object]]:
        return [{k: v for k, v in row.items() if k != "loaded_at"} for row in rows]

    assert without_time(await _content(desk)) == without_time(after)


@pytest.mark.parametrize(
    ("html", "problem"), [("<style>s{display:none}</style>", "style sheet"), ("<p></p>", "no text")]
)
def test_a_file_that_cant_be_read_is_named(tmp_path: Path, html: str, problem: str) -> None:
    path = tmp_path / "broken.htm"
    path.write_text(html)
    with pytest.raises(UnreadableFiling, match=rf"broken\.htm can't be read: .*{problem}"):
        read_filings(_with_redline(path))
