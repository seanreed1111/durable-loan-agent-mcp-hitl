"""HTML to blocks. The two files in fixtures/parser are the parser's samples."""

import pytest
from bs4 import BeautifulSoup
from hypothesis import given
from hypothesis import strategies as st

from loan_desk.filings.parsing import Block, UnreadableFiling, parse_filing
from tests.support import ROOT

SAMPLES = ROOT / "tests" / "fixtures" / "parser"


def _blocks(name: str) -> tuple[Block, ...]:
    return parse_filing((SAMPLES / name).read_bytes()).blocks


def _current(html: str) -> list[str]:
    return [block.current_text for block in parse_filing(html.encode()).blocks]


def test_a_redline_gives_the_current_text() -> None:
    blocks = _blocks("redline.htm")
    assert [block.current_text for block in blocks] == [
        "Section 1.2 Definitions.",
        "“Maturity Date” shall mean with respect to all Loans, September 18, 2028.",
        "3.2 SOFR Provisions",
        "Applicable Margin: 7.00% per annum.",
    ]
    assert blocks[2].full_text == "3.2 LIBORSOFR Provisions"
    assert [(run.mark, run.text) for run in blocks[2].runs] == [
        ("plain", "3.2 "),
        ("deleted", "LIBOR"),
        ("inserted", "SOFR"),
        ("plain", " Provisions"),
    ]


def test_hidden_elements_scripts_and_comments_are_dropped() -> None:
    text = "\n".join(block.full_text for block in _blocks("agreement.htm"))
    for gone in ("tracking", "HIDDEN", "margin", "comment", "Exhibit 10.1", "Copied"):
        assert gone not in text
    hidden = '<p>a<span style="visibility: hidden">b</span></p><table hidden><tr><td>c</table>'
    assert _current(hidden + '<table><tr style="display:none"><td>d</td></tr></table>') == ["a"]


def test_blocks_keep_their_order_and_kind() -> None:
    blocks = [(block.kind, block.current_text) for block in _blocks("agreement.htm")]
    assert blocks[1] == ("paragraph", "QUANTUM CORPORATION\n(AS BORROWER)")
    assert blocks[2] == ("paragraph", "Dated as of August 5, 2021")
    assert blocks[-7:] == [
        ("table_row", "Period | Minimum Liquidity"),
        ("table_row", "Fiscal quarter ending September 30, 2021 | $20,000,000"),
        ("list_item", "first list item"),
        ("list_item", "second list item"),
        ("paragraph", "Loose text directly in a div"),
        ("paragraph", "and a paragraph inside it"),
        ("paragraph", "trailing text"),
    ]


@pytest.mark.parametrize(
    "html",
    [
        "<s><p>old</p></s><p>new</p>",  # lxml would close the <s> before the paragraph
        "<p><s>old</p><p>older</s> new</p>",  # nor would it carry one over to the next
        '<div style="text-decoration:line-through"><p>old</p></div><p>new</p>',
        '<table><tr style="text-decoration:line-through"><td>old</td></tr></table>new',
    ],
)
def test_a_deletion_reaches_every_block_inside_it(html: str) -> None:
    assert [text for text in _current(html) if text] == ["new"]


def test_a_deleted_cell_takes_its_border_along() -> None:
    row = "<table><tr><td>{}</td><td>{}</td><td>{}</td></tr></table>"
    assert _current(row.format("Margin", "<s>8.75%</s>", "7.00%")) == ["Margin | 7.00%"]
    assert _current(row.format("<s>Margin</s>", "Spread", "")) == ["Spread"]
    (block,) = parse_filing(row.format("Margin", "<s>8.75%</s>", "7.00%").encode()).blocks
    assert block.full_text == "Margin | 8.75% | 7.00%"


def test_a_cell_isnt_split_inside_a_word() -> None:
    assert _current("<table><tr><td>LI<b>BOR</b></td><td>x</td></tr></table>") == ["LIBOR | x"]


def test_a_cell_with_several_paragraphs_is_read_paragraph_by_paragraph() -> None:
    blocks = parse_filing(
        b"<table><tr><td>2.1</td><td><p>Term Loans.</p><p>(a) One</p><li>(b) Two</li></td>"
        b"<td>last</td></tr></table>"
    ).blocks
    assert [(block.kind, block.current_text) for block in blocks] == [
        ("table_row", "2.1 | Term Loans."),
        ("paragraph", "(a) One"),
        ("list_item", "(b) Two"),
        ("table_row", "last"),
    ]


def test_a_table_inside_a_cell_keeps_its_place() -> None:
    inner = "<table><tr><td>a</td><td>b</td></tr></table>"
    assert _current(f"<table><tr><td><p>one</p>{inner}<p>two</p></td></tr></table>") == [
        "one",
        "a | b",
        "two",
    ]


def test_old_windows_quotes_and_invisible_characters() -> None:
    assert _current("<p>&#147;Matu&shy;rity&#8203; Date&#148;</p>") == ["“Maturity Date”"]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "windows-1252"])
def test_the_encoding_doesnt_have_to_be_declared(encoding: str) -> None:
    (block,) = parse_filing("<p>“Café”</p>".encode(encoding)).blocks
    assert block.full_text == "“Café”"


@pytest.mark.parametrize(
    "sheet",
    [
        "<style>.x{text-decoration:line-through}</style>",
        "<style>.x{display : none}</style>",
        "<style>.x{visibility:hidden}</style>",
        "<style>@import url(other.css);</style>",
        '<link rel="stylesheet" href="other.css">',
    ],
)
def test_a_style_sheet_that_could_hide_a_deletion_is_refused(sheet: str) -> None:
    with pytest.raises(UnreadableFiling, match="style sheet"):
        parse_filing(f"{sheet}<p class=x>old</p>".encode())


def test_unknown_styles_are_counted_by_how_their_text_was_marked() -> None:
    red = '<span style="color:red">{}</span>'
    filing = parse_filing(
        f"<p><s>{red.format('old')}</s> {red.format('')} {red.format('maybe old')}</p>"
        f"<p><font color=RED>also</font> <u>title</u></p><p hidden><u>x</u></p>".encode()
    )
    first, second = filing.unknown_styles
    assert (first.style, first.counts) == ("color: red", {"plain": 3, "deleted": 1})
    assert first.sample == "maybe old"
    assert (second.style, second.counts, second.sample) == ("<u>", {"plain": 1}, "title")


def test_paragraphs_inside_an_inline_tag_stay_apart() -> None:
    assert _current('<font size="2">a<p>b</p><h3>c</h3></font>') == ["a", "b", "c"]
    assert parse_filing(b"<h3>c</h3>").blocks[0].kind == "heading"


def test_hidden_elements_and_sheet_styles_are_reported() -> None:
    filing = parse_filing(
        b"<style>.r{color:red;margin:0} .b{color:black}</style><p hidden>x<s hidden>y</s></p>"
        b"<p style='visibility:hidden'>z</p><p class=r>text</p>"
    )
    assert filing.hidden_elements == 2
    assert filing.unknown_sheet_styles == ("color: red",)


@pytest.mark.parametrize("tag", ["div", "page"])
def test_tags_nested_too_deeply_are_refused(tag: str) -> None:
    with pytest.raises(UnreadableFiling, match="nested too deeply"):
        parse_filing((f"<{tag}>" * 3000 + "text").encode())


TAGS = "p div s ins li ul table tr td th b font h2 br center".split()  # noqa: SIM905


@given(
    st.lists(
        st.one_of(
            st.sampled_from([f"<{tag}>" for tag in TAGS] + [f"</{tag}>" for tag in TAGS]),
            st.text("abc ", min_size=1, max_size=4),
        ),
        max_size=25,
    )
)
def test_no_word_is_lost_or_read_twice_however_broken_the_html(pieces: list[str]) -> None:
    html = "".join(pieces)
    body = BeautifulSoup(html, "html5lib").body
    assert body is not None
    read = "".join(block.full_text for block in parse_filing(html.encode()).blocks)
    letters = str.maketrans("", "", " \n|")
    assert read.translate(letters) == body.get_text().translate(letters)


def test_an_empty_file_has_no_blocks() -> None:
    assert parse_filing(b"").blocks == ()
