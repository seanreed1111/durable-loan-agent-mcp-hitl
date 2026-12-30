import pytest
from hypothesis import given
from hypothesis import strategies as st

from loan_desk.filings.quotes import find_quote
from loan_desk.filings.redlines import Run, current_text
from loan_desk.ports import Section


def _section(*blocks: list[tuple[str, str]]) -> Section:
    return Section(
        section_id="1",
        heading="1",
        blocks=tuple(
            tuple(Run.model_validate({"mark": mark, "text": text}) for mark, text in block)
            for block in blocks
        ),
    )


REDLINE = _section(
    [("plain", "3.2 "), ("deleted", "LIBOR"), ("inserted", "SOFR"), ("plain", " Provisions")],
    [("deleted", "The Borrower will keep\nLiquidity of $5,000,000.")],
    [("plain", "The Borrower will report "), ("inserted", "each "), ("plain", "quarter.")],
)


@pytest.mark.parametrize(
    ("quote", "found"),
    [
        ("3.2 SOFR Provisions", "current"),
        ("3.2  SOFR\nProvisions", "current"),  # only white space differs
        ("3.2 LIBOR Provisions", "deleted"),
        ("3.2 LIBORSOFR Provisions", None),  # never what the filing said
        ("keep Liquidity of $5,000,000.", "deleted"),
        ("Provisions The Borrower will keep Liquidity", "deleted"),  # on into the next paragraph
        ("The Borrower will report each quarter.", "current"),
        ("The Borrower will report quarter.", None),  # was there, but no quoted word is deleted
        ("the borrower will keep", None),
        ("   ", None),
    ],
)
def test_what_a_quote_matches(quote: str, found: str | None) -> None:
    assert find_quote(REDLINE, quote) == found


def test_the_deleted_one_of_two_places_is_found() -> None:
    section = _section(
        [("plain", "a b"), ("inserted", " x"), ("plain", " c. ")], [("deleted", "a b c.")]
    )
    assert find_quote(section, "a b c.") == "deleted"


RUNS = st.lists(
    st.builds(
        Run,
        mark=st.sampled_from(["plain", "deleted", "inserted"]),
        text=st.text(alphabet="ab ", min_size=1, max_size=8),
    ),
    min_size=1,
    max_size=6,
)


@given(blocks=st.lists(RUNS, min_size=1, max_size=3), data=st.data())
def test_a_piece_of_the_current_text_is_always_current(
    blocks: list[list[Run]], data: st.DataObject
) -> None:
    section = Section(section_id="1", heading="1", blocks=tuple(tuple(runs) for runs in blocks))
    text = "\n".join(filter(None, map(current_text, section.blocks)))
    start = data.draw(st.integers(0, len(text)))
    piece = text[start : data.draw(st.integers(start, len(text)))]
    if piece.strip():
        assert find_quote(section, piece) == "current"


@given(blocks=st.lists(RUNS, min_size=1, max_size=3), quote=st.text(alphabet="ab ", max_size=6))
def test_without_deleted_words_nothing_counts_as_deleted(
    blocks: list[list[Run]], quote: str
) -> None:
    kept = tuple(tuple(run for run in runs if run.mark != "deleted") for runs in blocks)
    assert find_quote(Section(section_id="1", heading="1", blocks=kept), quote) != "deleted"
