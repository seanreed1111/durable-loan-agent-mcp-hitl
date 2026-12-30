"""Is a quote really in the filing, and does the filing still say it?"""

from typing import Literal

from loan_desk.ports import Section

QuoteMatch = Literal["current", "deleted"]


def find_quote(section: Section, quote: str) -> QuoteMatch | None:
    """Exact words in order. Only line breaks and runs of spaces may differ.

    ``current`` means that the section says it now. ``deleted`` means that it said so before this
    redline, and that at least one of the quoted words was struck out.
    """
    wanted = " ".join(quote.split())
    if not wanted:
        return None
    if wanted in " ".join(section.text.split()):
        return "current"

    # The section as it was: with the deleted words, without the inserted ones.
    before: list[tuple[str, bool]] = []
    for runs in section.blocks:
        for run in runs:
            if run.mark != "inserted":
                before += [(character, run.mark == "deleted") for character in run.text]
        before.append((" ", False))
    text, is_deleted = _single_spaces(before)
    start = text.find(wanted)
    while start >= 0:
        if any(is_deleted[start : start + len(wanted)]):
            return "deleted"
        start = text.find(wanted, start + 1)
    return None


def _single_spaces(characters: list[tuple[str, bool]]) -> tuple[str, list[bool]]:
    """Each run of white space as one space, which never counts as a deleted word."""
    kept: list[tuple[str, bool]] = []
    for character, is_deleted in characters:
        if not character.isspace():
            kept.append((character, is_deleted))
        elif kept and kept[-1][0] != " ":
            kept.append((" ", False))
    return "".join(character for character, _ in kept), [is_deleted for _, is_deleted in kept]
