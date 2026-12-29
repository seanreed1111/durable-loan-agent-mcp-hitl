"""An HTML filing as a list of blocks: paragraphs, list items, headings and table rows.

Adapted from github.com/seanreed1111/credit-agreement-rag (MIT) at
0df65b905477fabc803207b38eea8bbde0b7d0e0, src/credit_agreement_rag/parsing.py. Changed: words are
marked as deleted or inserted, cells aren't split inside a word, a cell with several paragraphs
is read paragraph by paragraph, and the HTML is read with html5lib. lxml closes an ``<s>`` as
soon as a paragraph opens inside it, which would turn a deleted paragraph into current text.
html5lib follows the rules that browsers follow.
"""

import re
from collections import Counter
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
# A style sheet can strike text out or hide it by class. This parser reads inline styles only, so
# it refuses such a file, or one whose style sheet is elsewhere, instead of taking deleted words
# for current ones.
_RULE_THAT_MATTERS = re.compile(
    r"line-through|display\s*:\s*none|visibility\s*:\s*(hidden|collapse)|@import", re.IGNORECASE
)
_RULE_BODY = re.compile(r"\{([^{}]*)\}")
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
    unknown_sheet_styles: tuple[str, ...]  # set by a style sheet, so for text that isn't known
    hidden_elements: int  # left out, because a browser doesn't show them


def parse_filing(html: bytes) -> ParsedFiling:
    try:
        soup = BeautifulSoup(html.decode("utf-8-sig"), "html5lib")
    except UnicodeDecodeError:
        soup = BeautifulSoup(html, "html5lib")  # the declared encoding, or Windows-1252
    sheets = [str(sheet) for sheet in soup.find_all("style")]
    if soup.find("link", rel="stylesheet") or any(map(_RULE_THAT_MATTERS.search, sheets)):
        raise UnreadableFiling(
            "it has a style sheet that strikes out or hides text, or that is in another file, and "
            "only inline styles are read"
        )
    reader = _Reader()
    if soup.body is not None:
        try:
            reader.read(soup.body, "plain", "paragraph")
        except RecursionError:
            raise UnreadableFiling("its tags are nested too deeply") from None
    rules = [read_style(body) for sheet in sheets for body in _RULE_BODY.findall(sheet)]
    return ParsedFiling(
        blocks=tuple(reader.blocks),
        unknown_styles=reader.unknown_styles(),
        unknown_sheet_styles=tuple(sorted({u for rule in rules for u in unknown_styles("", rule)})),
        hidden_elements=reader.hidden_elements,
    )


def _holds_a_block(element: Tag) -> bool:
    return element.name in _BLOCK_TAGS or any(
        isinstance(inner, Tag) and inner.name in _BLOCK_TAGS for inner in element.descendants
    )


class _Reader:
    """Walks the document once, collecting blocks and the styles it doesn't know."""

    def __init__(self) -> None:
        self.blocks: list[Block] = []
        self.hidden_elements = 0
        self._styles: Counter[tuple[str, Mark]] = Counter()
        self._samples: dict[tuple[str, Mark], str] = {}

    def read(self, element: Tag, around: Mark, kind: BlockKind) -> None:
        """Add the blocks of an element that can hold several."""
        mark = self._enter(element, around)
        if mark is None:
            return
        if element.name == "tr":
            self._read_row(element, mark)
            return
        kind = _KINDS.get(element.name, kind)
        loose: list[tuple[Mark, str]] = []  # text that isn't in a block of its own
        for child in element.children:
            if isinstance(child, Tag) and _holds_a_block(child):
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
            style = read_style(f"color: {element['color']}; {element.get('style') or ''}")
        if element.name in _DROPPED:
            return None
        if element.has_attr("hidden") or is_hidden(style):
            self.hidden_elements += 1
            return None
        mark = mark_of(element.name, style, around)
        for name in unknown_styles(element.name, style):
            self._styles[name, mark] += 1
            if (name, mark) not in self._samples:
                sample = " ".join(element.get_text(" ").split())[:_SAMPLE_LENGTH]
                if sample:
                    self._samples[name, mark] = sample
        return mark

    def _words(self, node: object, around: Mark) -> list[tuple[Mark, str]]:
        """The text of a node that has no blocks in it."""
        if type(node) is NavigableString:  # not a comment, which is a subclass
            return [(around, drop_invisible(node))]
        if not isinstance(node, Tag):
            return []
        if node.name == "br":
            return [(around, LINE_BREAK)]
        mark = self._enter(node, around)
        if mark is None:
            return []
        return [piece for child in node.children for piece in self._words(child, mark)]

    def _read_row(self, row: Tag, mark: Mark) -> None:
        """Add a table row as "cell | cell", without its empty cells.

        Tables are used for layout too: a number in one cell, several paragraphs in the next. After
        a cell with more than one block, its other blocks follow on their own.
        """
        before, self.blocks = self.blocks, []
        cells: list[tuple[Run, ...]] = []
        for child in row.children:  # mostly cells, but broken HTML can have anything here
            if isinstance(child, Tag):
                self.read(child, mark, "paragraph")
            else:
                self._add("paragraph", even_out(self._words(child, mark)))
            blocks, self.blocks = self.blocks, []
            if blocks:
                cells.append(blocks[0].runs)
            if len(blocks) > 1:
                before += [Block(kind="table_row", runs=_joined(cells)), *blocks[1:]]
                cells = []
        self.blocks = before
        self._add("table_row", _joined(cells))


def _joined(cells: list[tuple[Run, ...]]) -> tuple[Run, ...]:
    """A border goes with the cell after it, so a deleted cell takes one border along."""
    pieces: list[tuple[Mark, str]] = []
    has_current_text = False
    for number, cell in enumerate(cells):
        stays = bool(current_text(cell))
        if number:
            pieces.append(("plain" if has_current_text and stays else "deleted", CELL_BORDER))
        has_current_text = has_current_text or stays
        pieces += [(run.mark, run.text) for run in cell]
    return join_runs(pieces)
