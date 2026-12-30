"""Blocks to sections, with ids that come from the filing's own numbers."""

import pytest

from loan_desk.filings.outline import FilingSection, outline
from loan_desk.filings.parsing import Block, parse_filing
from loan_desk.filings.redlines import Run
from tests.support import ROOT, tiny_loan


def _outline(*lines: str) -> list[tuple[str, str]]:
    blocks = [Block(kind="paragraph", runs=(Run(mark="plain", text=line),)) for line in lines]
    return [(section.section_id, section.heading) for section in outline(blocks)]


def _ids(*lines: str) -> list[str]:
    return [section_id for section_id, _ in _outline(*lines)]


def _sections(html: str) -> tuple[FilingSection, ...]:
    return outline(parse_filing(html.encode()).blocks)


@pytest.mark.parametrize(
    ("line", "section_id", "heading"),
    [
        ("ARTICLE X EVENTS OF DEFAULT", "article-x", "ARTICLE X EVENTS OF DEFAULT"),
        ("Article 7.", "article-7", "Article 7"),
        ("Section 10.1 Events of Default.", "10.1", "Section 10.1 Events of Default"),
        ("SECTION 1. Amendments. The Agreement is", "1", "SECTION 1. Amendments"),
        ("3. Conditions Precedent. This Amendment", "3", "3. Conditions Precedent"),
        ("7.12 Fiscal Year. Change its fiscal year", "7.12", "7.12 Fiscal Year"),
        ("7.12 | Fiscal Year", "7.12", "7.12 Fiscal Year"),
        ("6.5 [Reserved]", "6.5", "6.5 [Reserved]"),
        ("Recital A", "recital-a", "Recital A"),
        ("1. Amendments to Credit Agreement", "1", "1. Amendments to Credit Agreement"),
        ("Section 2.01 — Term Loans. The", "2.01", "Section 2.01 — Term Loans"),
    ],
)
def test_a_numbered_line_starts_a_section(line: str, section_id: str, heading: str) -> None:
    assert _outline(line, "Body.") == [(section_id, heading)]


@pytest.mark.parametrize(
    "line",
    [
        "The Borrower shall pay",
        "$3,000,000 or more",
        "2.5 times EBITDA",
        "Section 3.2 of the Credit Agreement is amended",
        "Section 3.2(a) is amended",
        "Article VII of the Credit Agreement",
        "Exhibit A hereto is replaced",
        "SCHEDULE OF LENDERS",
        "Exhibit 10.1",
    ],
)
def test_a_sentence_about_a_section_doesnt_start_one(line: str) -> None:
    assert _ids(line) == ["preamble"]


def test_every_block_is_in_one_section_in_order() -> None:
    blocks = parse_filing((ROOT / "tests/fixtures/parser/agreement.htm").read_bytes()).blocks
    sections = outline(blocks)
    assert [block for section in sections for block in section.blocks] == list(blocks)
    assert [s.section_id for s in sections] == ["preamble", "article-i", "1.2", "7.12"]


def test_a_heading_is_read_from_its_current_text() -> None:
    (section,) = _sections("<p>3.<s>1</s><ins>2</ins> <s>LIBOR</s><ins>SOFR</ins> Provisions</p>")
    assert (section.section_id, section.heading) == ("3.2", "3.2 SOFR Provisions")


def test_a_deleted_heading_stays_in_the_section_before_it() -> None:
    first, second = _sections("<p>7.1 Kept</p><p><s>7.2 Gone</s></p><p>7.2 New</p>")
    assert [block.full_text for block in first.blocks] == ["7.1 Kept", "7.2 Gone"]
    assert second.section_id == "7.2"


@pytest.mark.parametrize(
    ("line", "section_id"),
    [
        ("Exhibit A-1 Form of Note", "exhibit-a-1"),
        ("SCHEDULE 1.1 Commitments", "schedule-1.1"),
        ("Annex II", "annex-ii"),
    ],
)
def test_an_attachment_starts_a_section_after_the_numbered_ones(line: str, section_id: str) -> None:
    assert _outline("1.1 Terms", line, "Body.")[1] == (section_id, line)
    assert _ids(line, "1.1 Terms") == ["preamble", "1.1"]


def test_an_exhibit_with_its_own_numbers_doesnt_clash() -> None:
    assert _ids(
        "Section 1. Amendments", "Exhibit A Credit Agreement", "Text.", "ARTICLE I", "1.1 Terms",
        "Exhibit A", "1.2 More", "Exhibit B Form of Note", "1. Promise to pay. The",
    ) == ["1", "exhibit-a", "exhibit-a/article-i", "exhibit-a/1.1", "exhibit-a/1.2",
          "exhibit-b", "exhibit-b/1"]  # fmt: skip


def test_a_number_used_twice_gets_a_count() -> None:
    assert _ids("Section 1. One", "Section 1. Again", "Section 1. And again") == [
        "1", "1~2", "1~3",
    ]  # fmt: skip


@pytest.mark.parametrize(
    "contents",
    [
        ("ARTICLE I | DEFINITIONS | 1", "1.1 Accounting Terms.....1", "Exhibit A Form of Note"),
        ("ARTICLE I DEFINITIONS", "1.1 Accounting Terms", "2.1 Loans", "2.9 Dropped since"),
    ],
)
def test_a_table_of_contents_starts_no_sections(contents: tuple[str, ...]) -> None:
    agreement = ("ARTICLE I DEFINITIONS", "1.1 Accounting Terms", "Body.", "2.1 Loans", "Body.")
    expected = ["preamble", "article-i", "1.1", "2.1"]
    assert _ids("CREDIT AGREEMENT", *contents, *agreement) == expected
    assert _ids("CREDIT AGREEMENT", *contents, "EXHIBITS", "Exhibit A Note", *agreement) == expected


def test_real_headings_in_a_row_all_start_sections() -> None:
    assert _ids("2.1 Payments to Tranche 1", "2.2 Payments to Tranche 2", "2.3 [Reserved]") == [
        "2.1", "2.2", "2.3",
    ]  # fmt: skip
    long = "The Borrower represents that this sentence is far too long to be the name of a section."
    amendment = [f"1.{n} {long}" for n in (1, 2, 3)]
    assert _ids(*amendment, "Exhibit A Agreement", "1.1 Terms", "Body.")[:3] == [
        "1.1",
        "1.2",
        "1.3",
    ]


def test_a_long_heading_is_cut_at_a_word() -> None:
    ((_, heading),) = _outline("2.1 The Lender " + "shall make a loan " * 20)
    assert heading.startswith("2.1 The Lender shall make a loan")
    assert heading.endswith(" ...")
    assert len(heading) <= 80


def test_the_tiny_loan_keeps_the_ids_that_its_script_uses() -> None:
    ids = {
        filing.document_id: [
            s.section_id for s in outline(parse_filing(filing.path.read_bytes()).blocks)
        ]
        for filing in tiny_loan().filings
    }
    assert ids == {
        "credit-agreement": ["preamble", "1.1", "2.1", "6.1"],
        "amendment-1": ["preamble", "1", "2"],
        "amendment-2": ["preamble", "1", "2", "3"],
    }
