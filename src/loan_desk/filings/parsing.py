"""An HTML filing as a list of blocks: paragraphs, list items, headings and table rows.

Adapted from github.com/seanreed1111/credit-agreement-rag (MIT) at
0df65b905477fabc803207b38eea8bbde0b7d0e0, src/credit_agreement_rag/parsing.py. Changed: words are
marked as deleted or inserted, cells aren't split inside a word, a table used for layout is read
paragraph by paragraph, and the HTML is read with html5lib. lxml closes an ``<s>`` as soon as a
paragraph opens inside it, which would turn a deleted paragraph into current text. html5lib
follows the rules that browsers follow.
"""

import re
from collections import Counter
from collections.abc import Iterable
from typing import Literal

from bs4 import BeautifulSoup, NavigableString, Tag
from pydantic import BaseModel, ConfigDict

from loan_desk.filings.redlines import (
    LINE_BREAK,
    Mark,
    Run,
    current_text,
    even_out,
    full_text,
    is_hidden,
    join_runs,
    mark_of,
    read_style,
    unknown_styles,
)
from loan_desk.filings.textnorm import drop_invisible

BlockKind = Literal["paragraph", "list_item", "heading", "table_row"]

_DROPPED = frozenset({"script", "style", "head", "title", "meta", "link", "noscript", "template"})
_KINDS: dict[str, BlockKind] = {
    "p": "paragraph",
    "li": "list_item",
    **dict.fromkeys(("h1", "h2", "h3", "h4", "h5", "h6"), "heading"),
}
_BLOCK_TAGS = frozenset(
    """
    html body div section article main header footer aside center blockquote pre form fieldset
    address figure figcaption p h1 h2 h3 h4 h5 h6 ul ol li dl dt dd hr
    table caption thead tbody tfoot tr td th
    """.split()  # noqa: SIM905
)
# A class can strike text out or hide it from a style sheet. This parser reads inline styles only,
# so it refuses such a file instead of taking deleted words for current ones.
_CLASS_THAT_MATTERS = re.compile(
    r"line-through|display\s*:\s*none|visibility\s*:\s*(hidden|collapse)", re.IGNORECASE
)
_SAMPLE_LENGTH = 60
CELL_BORDER = " | "


class UnreadableFiling(ValueError):
    """The parser can't tell what this file's current text is."""


class Block(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: BlockKind
    runs: tuple[Run, ...]

    @property
    def current_text(self) -> str:
        return current_text(self.runs)

    @property
    def full_text(self) -> str:
        return full_text(self.runs)


class UnknownStyle(BaseModel):
    """A style the parser doesn't know, and how the text that has it was marked."""

    model_config = ConfigDict(frozen=True)

    style: str
    counts: dict[Mark, int]
    sample: str  # the start of the first text that has it, preferring text marked plain


class ParsedFiling(BaseModel):
    model_config = ConfigDict(frozen=True)

    blocks: tuple[Block, ...]
    unknown_styles: tuple[UnknownStyle, ...]  # most frequent first


def parse_filing(html: bytes) -> ParsedFiling:
    try:
        soup = BeautifulSoup(html.decode("utf-8-sig"), "html5lib")
    except UnicodeDecodeError:
        soup = BeautifulSoup(html, "html5lib")  # the declared encoding, or Windows-1252
    if any(_CLASS_THAT_MATTERS.search(str(sheet)) for sheet in soup.find_all("style")):
        raise UnreadableFiling("its style sheet strikes out or hides text, not only inline styles")
    reader = _Reader()
    if soup.body is not None:
        reader.read(soup.body, "plain", "paragraph")
    return ParsedFiling(blocks=tuple(reader.blocks), unknown_styles=reader.unknown_styles())


class _Reader:
    """Walks the document once, collecting blocks and the styles it doesn't know."""

    def __init__(self) -> None:
        self.blocks: list[Block] = []
        self._styles: Counter[tuple[str, Mark]] = Counter()
        self._samples: dict[tuple[str, Mark], str] = {}

    def read(self, element: Tag, around: Mark, kind: BlockKind) -> None:
        """Add the blocks of an element that can hold several."""
        mark = self._enter(element, around)
        if mark is None:
            return
        if element.name == "tr" and element.find("table") is None:
            self._add("table_row", self._row(element, mark))
            return
        kind = _KINDS.get(element.name, kind)
        loose: list[Run] = []  # text that isn't in a block of its own
        for child in element.children:
            if isinstance(child, Tag) and (
                child.name in _BLOCK_TAGS or child.find(_BLOCK_TAGS) is not None
            ):
                self._add(kind, even_out(loose))
                loose = []
                self.read(child, mark, kind)
            else:
                loose += self._words(child, mark)
        self._add(kind, even_out(loose))

    def unknown_styles(self) -> tuple[UnknownStyle, ...]:
        found: dict[str, dict[Mark, int]] = {}
        for (style, mark), count in self._styles.items():
            found.setdefault(style, {})[mark] = count
        marks: tuple[Mark, ...] = ("plain", "inserted", "deleted")
        return tuple(
            UnknownStyle(
                style=style,
                counts=counts,
                sample=next(
                    (self._samples[style, m] for m in marks if (style, m) in self._samples), ""
                ),
            )
            for style, counts in sorted(
                found.items(), key=lambda item: (-sum(item[1].values()), item[0])
            )
        )

    def _add(self, kind: BlockKind, runs: tuple[Run, ...]) -> None:
        if runs:
            self.blocks.append(Block(kind=kind, runs=runs))

    def _enter(self, element: Tag, around: Mark) -> Mark | None:
        """The mark for the element's text, or None if nobody can see it. Notes its styles."""
        style = read_style(str(element.get("style") or ""))
        if element.name == "font" and element.get("color"):
            style = read_style(f"color: {element['color']}") | style
        if element.name in _DROPPED or element.has_attr("hidden") or is_hidden(style):
            return None
        mark = mark_of(element.name, style, around)
        for name in unknown_styles(element.name, style):
            self._styles[name, mark] += 1
            if (name, mark) not in self._samples:
                sample = " ".join(element.get_text(" ").split())[:_SAMPLE_LENGTH]
                if sample:
                    self._samples[name, mark] = sample
        return mark

    def _words(self, node: object, around: Mark) -> list[Run]:
        """All the text in a node, in one piece. Blocks inside it are set apart by a space."""
        if type(node) is NavigableString:  # not a comment, which is a subclass
            return [Run(mark=around, text=drop_invisible(node))]
        if not isinstance(node, Tag):
            return []
        if node.name == "br":
            return [Run(mark=around, text=LINE_BREAK)]
        mark = self._enter(node, around)
        if mark is None:
            return []
        words = [run for child in node.children for run in self._words(child, mark)]
        if node.name in _BLOCK_TAGS:
            space = Run(mark=mark, text=" ")
            return [space, *words, space]
        return words

    def _row(self, row: Tag, mark: Mark) -> tuple[Run, ...]:
        """One table row as "cell | cell". Empty cells are left out."""
        cells = [
            even_out(
                run.model_copy(update={"text": run.text.replace(LINE_BREAK, " ")})
                for run in self._words(cell, mark)
            )
            for cell in row.find_all(["td", "th"], recursive=False)
        ]
        return join_runs(_between_borders([cell for cell in cells if cell]))


def _between_borders(cells: list[tuple[Run, ...]]) -> Iterable[Run]:
    """A border goes with the cell after it, so a deleted cell takes one border along."""
    has_current_text = False
    for number, cell in enumerate(cells):
        stays = bool(current_text(cell))
        if number:
            yield Run(mark="plain" if has_current_text and stays else "deleted", text=CELL_BORDER)
        has_current_text = has_current_text or stays
        yield from cell
