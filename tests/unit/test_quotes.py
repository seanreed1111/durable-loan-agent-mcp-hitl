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
        ("OFR Provisions", None),  # starts inside a word
        ("3.2 SOFR Prov", None),
        ("Liquidity of $5,000", None),  # ends inside a number
    ],
)
def test_what_a_quote_matches(quote: str, found: str | None) -> None:
    assert find_quote(REDLINE, quote) == found


@pytest.mark.parametrize(
    ("text", "quote", "found"),
    [
        ("Margin is 16.50% per annum.", "6.50% per annum", None),
        ("Margin is 16.50% per annum.", "16.50% per annum", "current"),
        ("a loan of $25,000,000.", "5,000,000", None),
        ("a loan of $25,000,000.", "000,000", None),
        ("a loan of $25,000,000.", "$25,000,000", "current"),
        ("unable to pay", "able to pay", None),
        ("unable to pay, or able to pay", "able to pay", "current"),
        ("a non-default rate", "default rate", "current"),
        ("Margin is 6 1/2% per annum.", "1/2% per annum", None),
        ("Margin is 6 1/2% per annum.", "2% per annum", None),
        ("Margin is 6 1/2% per annum.", "Margin is 6", None),
        ("Margin is 6 1/2% per annum.", "6 1/2% per annum", "current"),
        ("In 2028 1.5 million", "1.5 million", "current"),
        ("Section 6 applies", "Section 6", "current"),
    ],
)
def test_a_quote_has_whole_words_and_numbers(text: str, quote: str, found: str | None) -> None:
    assert find_quote(_section([("plain", text)]), quote) == found


def test_a_space_that_came_with_an_inserted_word_separated_words_before_too() -> None:
    section = _section([("deleted", "LIBOR"), ("inserted", "SOFR "), ("plain", "plus")])
    assert find_quote(section, "LIBOR plus") == "deleted"


def test_words_that_only_touch_because_of_the_redline_are_whole() -> None:
    section = _section([("deleted", "the Closing Date"), ("plain", "with respect to all Loans")])
    assert find_quote(section, "the Closing Date") == "deleted"
    assert find_quote(section, "the Closing Dat") is None


def test_a_number_with_one_digit_struck_out_is_still_one_number() -> None:
    margin = [("plain", "1"), ("deleted", "6"), ("inserted", "7"), ("plain", ".50% per annum")]
    assert find_quote(_section(margin), "6.50% per annum") is None
    assert find_quote(_section(margin), "16.50% per annum") == "deleted"
    amount = [("plain", "$1"), ("deleted", "5"), ("plain", ",000,000 of Liquidity")]
    assert find_quote(_section(amount), "5,000,000 of Liquidity") is None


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
    end = data.draw(st.integers(start, len(text)))
    piece = text[start:end]
    is_whole = all(
        place in (0, len(text)) or text[place - 1].isspace() or text[place].isspace()
        for place in (start, end)
    )
    if piece.strip() and is_whole:
        assert find_quote(section, piece) == "current"


@given(blocks=st.lists(RUNS, min_size=1, max_size=3), quote=st.text(alphabet="ab ", max_size=6))
def test_without_deleted_words_nothing_counts_as_deleted(
    blocks: list[list[Run]], quote: str
) -> None:
    kept = tuple(tuple(run for run in runs if run.mark != "deleted") for runs in blocks)
    assert find_quote(Section(section_id="1", heading="1", blocks=kept), quote) != "deleted"
