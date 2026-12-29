"""Groups a filing's blocks into sections, and gives each section an id.

A section starts at a numbered line: "ARTICLE VII", "Section 2.1 The Loans", "7.12 Fiscal Year"
or "3. Conditions Precedent." Its id is that number, so it is the same every time the filing is
read. What comes before the first one is the section ``preamble``. An exhibit often holds a whole
second agreement with numbers of its own, so ids inside it start with the exhibit's id:
``exhibit-a/7.12``.

The first patterns are adapted from github.com/seanreed1111/credit-agreement-rag (MIT) at
0df65b905477fabc803207b38eea8bbde0b7d0e0, src/credit_agreement_rag/parsing.py.
"""

import re
import textwrap
from collections.abc import Sequence
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict

from loan_desk.filings.parsing import CELL_BORDER, Block
from loan_desk.filings.textnorm import normalize

PREAMBLE = "preamble"
_HEADING_LENGTH = 80

# After the number comes a title, a bracket or a quote. "Section 3.2 of the Credit Agreement is
# amended" is a sentence about a section and not the start of one.
_TITLE = r"""(?:[.:]?\s+(?P<title>[A-Z\["].*)|[.:]?$)"""
_ARTICLE = re.compile(rf"(?i:article)\s+(?P<number>[IVXLC]+|\d{{1,2}}){_TITLE}")
_SECTION = re.compile(rf"(?i:section)\s+(?P<number>\d+(?:\.\d+)*){_TITLE}")
_DECIMAL = re.compile(r"""(?P<number>\d+(?:\.\d+)+)\.?\s+(?P<title>[A-Z\[].*)""")
_COUNTED = re.compile(r"(?P<number>\d{1,2})\.\s+(?P<title>[A-Z][^.]{2,80}\..*)")
_RECITAL = re.compile(rf"(?i:recital)\s+(?P<number>[A-Z]){_TITLE}")
_ATTACHMENT = re.compile(
    r"(?P<kind>(?i:exhibit|annex|appendix|schedule))\s+"
    rf"(?P<number>[A-Z](?:-\d+)?|[IVX]+|\d+(?:\.\d+)*){_TITLE}"
)
_RUN_IN = re.compile(r"""(.+?)\.\s+[A-Z("\[]""")  # "Fiscal Year. Change its fiscal year ..."
_PAGE_NUMBER = re.compile(r"[\s.]\d{1,3}$")


class FilingSection(BaseModel):
    model_config = ConfigDict(frozen=True)

    section_id: str
    heading: str
    blocks: tuple[Block, ...]


@dataclass(frozen=True)
class _Heading:
    key: str  # the section's own part of the id
    text: str
    is_attachment: bool
    ends_in_page_number: bool


def outline(blocks: Sequence[Block]) -> tuple[FilingSection, ...]:
    """Every block, in order, in exactly one section."""
    found = [_heading_of(block) for block in blocks]
    sections: list[tuple[str, str, list[Block]]] = [(PREAMBLE, "Preamble", [])]
    used = {PREAMBLE: 1}
    attachment = ""
    for number, (block, heading) in enumerate(zip(blocks, found, strict=True)):
        if heading and not _is_listed(found, number) and heading.key != attachment:
            section_id = heading.key
            if heading.is_attachment:
                attachment = heading.key
            elif attachment:
                section_id = f"{attachment}/{heading.key}"
            used[section_id] = used.get(section_id, 0) + 1
            if used[section_id] > 1:
                section_id = f"{section_id}~{used[section_id]}"
            sections.append((section_id, heading.text, []))
        sections[-1][2].append(block)
    return tuple(
        FilingSection(section_id=section_id, heading=heading, blocks=tuple(own))
        for section_id, heading, own in sections
        if own
    )


def _heading_of(block: Block) -> _Heading | None:
    """Read from the current text, so a section that was renumbered has its new number."""
    text = normalize(block.current_text.replace(CELL_BORDER, " "))
    is_attachment = False
    if match := _ARTICLE.fullmatch(text):
        key, title = f"article-{match['number'].lower()}", match["title"]
    elif match := _SECTION.fullmatch(text) or _DECIMAL.fullmatch(text) or _COUNTED.fullmatch(text):
        key, title = match["number"], match["title"]
    elif match := _RECITAL.fullmatch(text):
        key, title = f"recital-{match['number'].lower()}", match["title"]
    elif match := _ATTACHMENT.fullmatch(text):
        kind, number = match["kind"].lower(), match["number"].lower()
        if kind == "exhibit" and number[0].isdigit():
            return None  # "Exhibit 10.1" is the number that the SEC gives the whole file
        key, title = f"{kind}-{number}", match["title"]
        is_attachment = True
    else:
        return None
    if title and (run_in := _RUN_IN.match(title)):
        text = text.removesuffix(title) + run_in[1]
    return _Heading(
        key=key,
        text=textwrap.shorten(text.rstrip(" .:;"), _HEADING_LENGTH, placeholder=" ..."),
        is_attachment=is_attachment,
        ends_in_page_number=bool(title and _PAGE_NUMBER.search(title)),
    )


def _is_listed(headings: Sequence[_Heading | None], number: int) -> bool:
    """True for a line in a table of contents or a list of exhibits, which starts no section."""
    heading = headings[number]
    neighbours = [headings[i] for i in (number - 1, number + 1) if 0 <= i < len(headings)]
    return heading is not None and any(
        (other.ends_in_page_number and heading.ends_in_page_number)
        or (other.is_attachment and heading.is_attachment and other.key != heading.key)
        for other in neighbours
        if other is not None
    )
