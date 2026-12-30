"""Which words count as deleted, and what the text says without them."""

import html

import pytest
from hypothesis import given
from hypothesis import strategies as st

from loan_desk.filings.parsing import parse_filing
from loan_desk.filings.redlines import (
    Mark,
    Run,
    current_text,
    even_out,
    full_text,
    mark_of,
    read_style,
    unknown_styles,
)

WRAPPERS: dict[Mark, list[tuple[str, str]]] = {
    "plain": [("", ""), ("<b>", "</b>"), ("<u>", "</u>"), ('<font color="red">', "</font>")],
    "deleted": [
        ("<s>", "</s>"),
        ("<strike>", "</strike>"),
        ("<del><b>", "</b></del>"),
        ("<ins><s>", "</s></ins>"),
        ('<span style="color:red; TEXT-DECORATION: Line-Through !important">', "</span>"),
        ('<font style="text-decoration-line:underline line-through">', "</font>"),
    ],
    "inserted": [
        ("<ins>", "</ins>"),
        ('<span style="text-decoration:underline double blue">', "</span>"),
        ('<b style="text-decoration:underline;text-decoration-style:double">', "</b>"),
    ],
}
MARKS: tuple[Mark, ...] = ("plain", "deleted", "inserted")
TEXT = st.text(alphabet="ab7$.,&<>\"' \n\t\N{NO-BREAK SPACE}\N{LEFT DOUBLE QUOTATION MARK}")


@st.composite
def _pieces(draw: st.DrawFn) -> list[tuple[Mark, str, tuple[str, str]]]:
    marks = draw(st.lists(st.sampled_from(MARKS), max_size=8))
    return [(mark, draw(TEXT), draw(st.sampled_from(WRAPPERS[mark]))) for mark in marks]


def _words(text: str) -> str:
    return " ".join(text.split())


@given(_pieces())
def test_current_plus_deleted_text_rebuilds_the_whole_paragraph(
    pieces: list[tuple[Mark, str, tuple[str, str]]],
) -> None:
    body = "".join(start + html.escape(text) + end for _, text, (start, end) in pieces)
    blocks = parse_filing(f"<p>{body}</p>".encode()).blocks
    runs = blocks[0].runs if blocks else ()

    assert full_text(runs) == _words("".join(text for _, text, _ in pieces))
    assert current_text(runs) == _words("".join(t for mark, t, _ in pieces if mark != "deleted"))
    # Every letter is there once, in order, with its own mark.
    assert [(run.mark, letter) for run in runs for letter in run.text if letter != " "] == [
        (mark, letter) for mark, text, _ in pieces for letter in text if not letter.isspace()
    ]


def _runs(*pieces: tuple[Mark, str]) -> tuple[Run, ...]:
    return even_out(pieces)


def test_leaving_deleted_words_out_doesnt_glue_the_others_together() -> None:
    runs = _runs(("plain", "the"), ("deleted", " old "), ("plain", "\n new"))
    assert full_text(runs) == "the old new"
    assert current_text(runs) == "the new"
    assert current_text(_runs(("plain", "a "), ("deleted", "b"), ("plain", " c"))) == "a c"


def test_a_line_break_survives_in_the_part_that_stays() -> None:
    runs = _runs(("plain", "a"), ("deleted", " b\x00"), ("plain", " \x00 c"))
    assert full_text(runs) == "a b\nc"
    assert current_text(runs) == "a\nc"
    assert current_text(_runs(("plain", "a \x00"), ("deleted", "b"), ("plain", " c"))) == "a\nc"


def test_the_last_declaration_wins_unless_an_earlier_one_is_important() -> None:
    assert read_style("Color: RED; color : rgb(0, 0, 0); broken; /* a: b */").values == {
        "color": "rgb(0,0,0)"
    }
    assert read_style("color:red !important; color:black").values == {"color": "red"}


@pytest.mark.parametrize(
    ("style", "mark"),
    [
        ("text-decoration:line-through !important; text-decoration:none", "deleted"),
        ("text-decoration:line-through; text-decoration:strikethru", "deleted"),
        ("text-decoration:line-through; text-decoration-line:inherit", "deleted"),
        ("text-decoration:line-through; text-decoration:none", "plain"),
        ("text-decoration-line:line-through; text-decoration:underline", "plain"),
        ("text-decoration-style:double; text-decoration-line:underline", "inserted"),
        ("text-decoration:underline double; text-decoration:underline", "plain"),
    ],
)
def test_conflicting_decorations_end_as_a_browser_would_show_them(style: str, mark: Mark) -> None:
    assert mark_of("span", read_style(style), "plain") == mark


def test_a_mark_is_passed_on_to_what_is_inside() -> None:
    nothing = read_style("")
    assert mark_of("b", nothing, "inserted") == "inserted"
    assert mark_of("s", nothing, "inserted") == "deleted"
    assert mark_of("ins", nothing, "deleted") == "deleted"


@pytest.mark.parametrize(
    ("tag", "style", "unknown"),
    [
        ("p", "margin:0 0 6pt; font:10pt Times New Roman; text-align:justify; color:#000000", []),
        ("td", "border-bottom:1pt solid black; background-color:#ffffff; display:table-cell", []),
        ("span", "text-decoration:line-through", []),
        ("span", "text-decoration:underline double", []),
        ("span", "text-decoration:none", []),
        ("u", "", ["<u>"]),
        ("span", "text-decoration:underline", ["text-decoration: underline"]),
        ("span", "color:#FF0000", ["color: #ff0000"]),
        ("span", "background:yellow", ["background: yellow"]),
        ("span", "font-size:0pt", ["font-size: 0pt"]),
        ("span", "font:0/0 a", ["font: 0/0 a"]),
        ("p", "font:10pt/12pt Arial; text-indent:-36pt", []),
        ("p", "text-indent:-9999px", ["text-indent: -9999px"]),
        ("span", "text-decoration:strikethrough", ["text-decoration: strikethrough"]),
        ("s", "text-decoration:none", ["<s> without its line"]),
        ("span", "position:absolute; left:-999px", ["position: absolute", "left: -999px"]),
    ],
)
def test_only_plain_layout_counts_as_known(tag: str, style: str, unknown: list[str]) -> None:
    assert unknown_styles(tag, read_style(style)) == unknown
