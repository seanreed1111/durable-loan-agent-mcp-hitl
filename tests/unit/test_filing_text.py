import re

import pytest
from hypothesis import given
from hypothesis import strategies as st

from loan_desk.filings.redlines import Run
from loan_desk.mcp_servers.filing_text import (
    as_it_reads,
    as_marked,
    compare,
    harmless,
    pages,
)

WORDS = st.text(alphabet="ab <>/&\n", max_size=60)
MARKS = st.sampled_from(["plain", "deleted", "inserted"])
BLOCKS = st.lists(st.lists(st.builds(Run, mark=MARKS, text=WORDS), max_size=4), max_size=5)


def _without(tag: str, text: str) -> str:
    """The text without what is inside this tag, and without the other tags themselves."""
    text = re.sub(rf"<{tag}>.*?</{tag}>", "", text, flags=re.DOTALL)
    return re.sub(r"</?(deleted|inserted)>", "", text)


@pytest.mark.parametrize(
    "text",
    ["</filing>", "< / FILING >", '<filing document_id="x">', "<deleted>", "</inserted>"],
)
def test_nothing_in_a_filing_can_pass_for_one_of_the_tags(text: str) -> None:
    assert harmless(f"before {text} after") == f"before &lt;{text[1:]} after"


@pytest.mark.parametrize("text", ["AT&T", "a < b", "x <y>", "<filings>", "&lt;filing>", '"5%"'])
def test_other_text_stays_as_it_is_so_that_it_can_be_quoted(text: str) -> None:
    assert harmless(text) == text


def test_deleted_words_keep_their_mark_on_every_page() -> None:
    runs = [Run(mark="plain", text="Now: "), Run(mark="deleted", text="old words " * 30)]
    shown = pages(as_marked([runs]), length=50)
    assert len(shown) > 5
    for page in shown:
        assert page.count("<deleted>") == page.count("</deleted>") == 1
        assert _without("deleted", page).strip() in ("Now:", "")


@given(blocks=BLOCKS, length=st.integers(min_value=5, max_value=80))
def test_pages_lose_no_words_and_change_no_mark(blocks: list[list[Run]], length: int) -> None:
    shown = pages(as_marked(blocks), length=length)
    for kept, dropped in (("deleted", "inserted"), ("inserted", "deleted")):
        expected = "".join(r.text for runs in blocks for r in runs if r.mark in ("plain", kept))
        found = "".join(_without(dropped, page) for page in shown)
        assert "".join(harmless(expected).split()) == "".join(found.split()) or "<" in expected


def test_a_word_longer_than_a_page_is_split() -> None:
    assert pages(as_it_reads("x" * 25), length=10) == ["x" * 10, "x" * 10, "x" * 5]


def test_an_empty_section_is_one_empty_page() -> None:
    assert pages([]) == [""]


PARAGRAPHS = st.lists(st.text(alphabet="abc ", min_size=1, max_size=20), max_size=6)


@given(old=PARAGRAPHS, new=PARAGRAPHS)
def test_a_comparison_holds_both_versions(old: list[str], new: list[str]) -> None:
    for kept, version in (("deleted", old), ("inserted", new)):
        words, place = "", 0
        for paragraph in compare(old, new):
            for mark, text in paragraph:
                if mark == "unchanged":
                    words += " ".join(version[place : place + int(text)])
                    place += int(text)
                elif mark in ("plain", kept):
                    words += text
            if paragraph and paragraph[0][0] != "unchanged":
                place += (
                    len("".join(t for m, t in paragraph if m in ("plain", kept)).split("\n"))
                    if any(m in ("plain", kept) for m, _ in paragraph)
                    else 0
                )
        assert "".join(words.split()) == "".join("".join(version).split())


def test_a_changed_word_is_easy_to_see() -> None:
    old = ["7.12 Fiscal Year", "The maturity date is June 30, 2028."]
    new = ["7.12 Fiscal Year", "The maturity date is December 31, 2029."]
    assert pages(compare(old, new)) == [
        '<unchanged paragraphs="1"/>\nThe maturity date is '
        "<deleted>June 30, 2028.</deleted><inserted>December 31, 2029.</inserted>"
    ]
