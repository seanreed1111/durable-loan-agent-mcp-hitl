"""Which words of a filing were deleted, and which were inserted.

An amended agreement is often filed as a redline: the old words struck out, the new ones next to
them. Read without the formatting, "3.2 LIBORSOFR Provisions" has both. Here a paragraph is a list
of runs, each marked plain, deleted or inserted. The current text leaves the deleted runs out.

Deleted: ``<s>``, ``<strike>``, ``<del>`` and any line-through style.
Inserted: ``<ins>`` and a double underline. A single underline is as common under a heading as
under an insertion, so it stays plain and is reported instead. The current text is the same
either way.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from itertools import groupby
from operator import itemgetter
from typing import Literal

from pydantic import BaseModel, ConfigDict

Mark = Literal["plain", "deleted", "inserted"]

LINE_BREAK = "\x00"  # stands for <br> until the white space is evened out; no HTML has it

DELETED_TAGS = frozenset({"s", "strike", "del"})

# Properties that only lay text out. Colours aren't here, because a redline can be told by its
# colour alone, and neither is anything that could move text out of sight.
_LAYOUT = re.compile(
    r"""
    (font-(family|style|weight|variant|stretch|kerning)|line-height|letter-spacing
    |word-spacing|white-space|text-(align|align-last|indent|transform|justify)|vertical-align
    |(margin|padding)(-(top|right|bottom|left))?|border(-.+)?|table-layout|empty-cells
    |(min-|max-)?(width|height)|box-sizing|float|clear|list-style(-.+)?
    |(page-)?break-(before|after|inside)|orphans|widows|hyphens|word-(break|wrap)|overflow-wrap)
    """,
    re.VERBOSE,
)
_VISIBLE_DISPLAY = re.compile(r"block|inline(-block)?|list-item|(inline-)?table(-.+)?|initial")
_BLACK = re.compile(r"black|windowtext|inherit|#0{3}|#0{6}|rgb\(0,0,0\)")
_NO_BACKGROUND = re.compile(r"none|transparent|inherit|white|#f{3}|#f{6}|rgb\(255,255,255\)")
_ZERO = re.compile(r"0*(\.0*)?(px|pt|em|rem|%|in|cm|mm)?")
_FAR_OFF = re.compile(r"-\d{3,}")  # text-indent:-9999px moves text out of sight
_NO_SIZE = re.compile(r"(^|.*\s)0[a-z%]*(/.*|\s.*)")  # font:0/0 a
_LINES = frozenset({"underline", "overline", "line-through", "blink"})
_SAME_AS_AROUND = frozenset({"inherit", "initial", "unset", "revert"})

_BLANK = re.compile(r"[\s\x00]")
_TOKENS = re.compile(r"[\s\x00]+|[^\s\x00]+")
_GAPS = re.compile(r"\s{2,}")


class Run(BaseModel):
    """Neighbouring words with the same mark."""

    model_config = ConfigDict(frozen=True)

    mark: Mark
    text: str


# --- Styles -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Style:
    """An element's own inline style, as a browser would settle it."""

    values: Mapping[str, str]  # by property, without the text decorations
    lines: frozenset[str] | None  # what is drawn on the text, or None if the style doesn't say
    is_double: bool
    unread: tuple[str, ...]  # text decorations that this module can't make out


def read_style(style: str) -> Style:
    """The last declaration of a property wins, unless an earlier one is ``!important``."""
    normal: list[tuple[str, str]] = []
    important: list[tuple[str, str]] = []
    for declaration in re.sub(r"/\*.*?\*/", "", style, flags=re.DOTALL).lower().split(";"):
        name, colon, value = declaration.partition(":")
        if colon and name.strip():
            value, mark, _ = value.partition("!")
            value = re.sub(r"\s*,\s*", ",", " ".join(value.split()))
            (important if mark else normal).append((name.strip(), value))

    values: dict[str, str] = {}
    lines: frozenset[str] | None = None
    is_double = False
    unread: list[str] = []
    for name, value in normal + important:
        words = set(value.split())
        if name == "text-decoration-style":
            is_double = "double" in words
        elif name in {"text-decoration", "text-decoration-line"}:
            if words & (_LINES | {"none"}):
                lines = frozenset(words & _LINES)
                is_double = "double" in words or (is_double and name.endswith("line"))
            elif not words <= _SAME_AS_AROUND:
                unread.append(f"{name}: {value}")  # a browser skips "strikethrough" as a mistake
        elif not name.startswith("text-decoration"):
            values[name] = value
    return Style(values=values, lines=lines, is_double=is_double, unread=tuple(unread))


def is_hidden(style: Style) -> bool:
    return style.values.get("display") == "none" or (
        style.values.get("visibility") in {"hidden", "collapse"}
    )


def mark_of(tag: str, style: Style, around: Mark) -> Mark:
    """The mark for an element's text. Deleted wins, whatever is around it or inside it."""
    lines = style.lines or frozenset()
    if around == "deleted" or tag in DELETED_TAGS or "line-through" in lines:
        return "deleted"
    if around == "inserted" or tag == "ins" or ("underline" in lines and style.is_double):
        return "inserted"
    return "plain"


def unknown_styles(tag: str, style: Style) -> list[str]:
    """What an element's formatting could mean that this module doesn't know, as "name: value"."""
    unknown = ["<u>"] if tag == "u" else []
    unknown += [
        f"{name}: {value}" for name, value in style.values.items() if not _is_known(name, value)
    ]
    unknown += style.unread
    lines = style.lines
    if tag in DELETED_TAGS and lines is not None and "line-through" not in lines:
        unknown.append(
            f"<{tag}> without its line"
        )  # marked deleted, but a browser shows it as normal
    if lines and "underline" in lines and not style.is_double and "line-through" not in lines:
        unknown.append("text-decoration: underline")
    unknown += [
        f"text-decoration: {line}" for line in ("overline", "blink") if line in (lines or ())
    ]
    return unknown


def _is_known(name: str, value: str) -> bool:
    match name:
        case "color":
            return bool(_BLACK.fullmatch(value))
        case "background" | "background-color":
            return bool(_NO_BACKGROUND.fullmatch(value))
        case "display":
            return value == "none" or bool(_VISIBLE_DISPLAY.fullmatch(value))
        case "visibility":
            return value in {"visible", "hidden", "collapse"}
        case "font-size":
            return not _ZERO.fullmatch(value)
        case "font":
            return not _NO_SIZE.fullmatch(value)
        case _:
            return bool(_LAYOUT.fullmatch(name)) and not _FAR_OFF.search(value)


# --- Runs -------------------------------------------------------------------------------


def join_runs(pieces: Iterable[tuple[Mark, str]]) -> tuple[Run, ...]:
    """Neighbours with the same mark become one run."""
    return tuple(
        Run(mark=mark, text="".join(text for _, text in same))
        for mark, same in groupby((piece for piece in pieces if piece[1]), key=itemgetter(0))
    )


def even_out(pieces: Iterable[tuple[Mark, str]]) -> tuple[Run, ...]:
    """One space between words, a line break where the filing has ``<br>``, none at the ends.

    Where only a part of the white space is deleted, the space that is left belongs to the part
    that stays. So "the<s> old </s> new" is "the new" without its deleted word, not "thenew".
    """
    evened: list[tuple[Mark, str]] = []
    gap: tuple[Mark, str] | None = None
    for mark, raw in pieces:
        for token in _TOKENS.findall(raw):
            if not _BLANK.match(token):
                if gap is not None and evened:
                    evened.append(gap)
                gap = None
                evened.append((mark, token))
                continue
            space = "\n" if LINE_BREAK in token else " "
            if gap is None or (gap[0] == "deleted" and mark != "deleted"):
                gap = (mark, space)
            elif space == "\n" and (gap[0] == "deleted") == (mark == "deleted"):
                gap = (gap[0], space)
    return join_runs(evened)


def full_text(runs: Iterable[Run]) -> str:
    """Every word, deleted ones included."""
    return "".join(run.text for run in runs)


def current_text(runs: Iterable[Run]) -> str:
    """What the filing says now: everything but the deleted words."""
    kept = "".join(run.text for run in runs if run.mark != "deleted")
    return _GAPS.sub(lambda gap: "\n" if "\n" in gap[0] else " ", kept).strip()
