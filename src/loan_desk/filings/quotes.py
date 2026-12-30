"""Is a quote really in the filing, and does the filing still say it?"""

import re
from collections.abc import Iterator, Set
from itertools import pairwise
from typing import Literal

from loan_desk.ports import Section

QuoteMatch = Literal["current", "deleted"]
_WORD = re.compile(r"\w+(?:[.,/]\d+)*")  # 5,000,000 is one word, and so is 1/2
_FRACTION = re.compile(r"\d+/\d")


def find_quote(section: Section, quote: str) -> QuoteMatch | None:
    """Exact, whole words in order. Only line breaks and runs of spaces may differ. "6.50%" isn't
    a quote of "16.50%".

    ``current`` means that the section says it now. ``deleted`` means that it said so before this
    redline, and that at least one of the quoted words was struck out.
    """
    wanted = " ".join(quote.split())
    if not wanted:
        return None
    now = " ".join(section.text.split())
    if any(_places(now, wanted)):
        return "current"

    # The section as it was: with the deleted words, without the inserted ones.
    before: list[tuple[str, bool]] = []
    for runs in section.blocks:
        for run in runs:
            if run.mark != "inserted":
                before += [(character, run.mark == "deleted") for character in run.text]
            elif run.text != run.text.strip():  # the space next to it separated words before, too
                before.append((" ", False))
        before.append((" ", False))
    text, is_deleted = _single_spaces(before)
    # Old and new words often touch, as in "Closing Datewith respect to". The mark parts them, but
    # not the digits of a number: with only the 6 of 16.50% struck out, 6.50% was never there.
    edges = {
        i
        for i, (one, two) in enumerate(pairwise(is_deleted), start=1)
        if one != two and (text[i - 1].isalpha() or text[i].isalpha())
    }
    if any(any(is_deleted[place]) for place in _places(text, wanted, edges)):
        return "deleted"
    return None


def _places(text: str, wanted: str, edges: Set[int] = frozenset()) -> Iterator[slice]:
    """Where the words are, leaving out places that start or end inside a word or a number."""
    start = text.find(wanted)
    while start >= 0:
        end = start + len(wanted)
        if all(place in edges or not _is_inside_a_word(text, place) for place in (start, end)):
            yield slice(start, end)
        start = text.find(wanted, start + 1)


def _is_inside_a_word(text: str, place: int) -> bool:
    before, after = text[max(place - 2, 0) : place], text[place:].removeprefix(" ")
    if before.rstrip()[-1:].isdigit() and " " in before[-1:] + text[place : place + 1]:
        return bool(_FRACTION.match(after))  # 6 1/2 is one number
    left = text.rfind(" ", 0, place) + 1
    right = text.find(" ", place)
    around = text[left : right if right >= 0 else len(text)]
    return any(word.start() < place - left < word.end() for word in _WORD.finditer(around))


def _single_spaces(characters: list[tuple[str, bool]]) -> tuple[str, list[bool]]:
    """Each run of white space as one space, which never counts as a deleted word."""
    kept: list[tuple[str, bool]] = []
    for character, is_deleted in characters:
        if not character.isspace():
            kept.append((character, is_deleted))
        elif kept and kept[-1][0] != " ":
            kept.append((" ", False))
    return "".join(character for character, _ in kept), [is_deleted for _, is_deleted in kept]
