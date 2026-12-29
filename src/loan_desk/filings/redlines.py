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
from typing import Literal

from pydantic import BaseModel, ConfigDict

Mark = Literal["plain", "deleted", "inserted"]

LINE_BREAK = "\x00"  # stands for <br> until the white space is evened out; no HTML has it

DELETED_TAGS = frozenset({"s", "strike", "del"})

# Properties that only lay text out. Colours aren't here, because a redline can be told by its
# colour alone, and neither is anything that could move text out of sight.
_LAYOUT = re.compile(
    r"""
    (font|font-(family|size|style|weight|variant|stretch|kerning)|line-height|letter-spacing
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
_DECORATIONS = ("text-decoration", "text-decoration-line", "text-decoration-style")

_BLANK = re.compile(r"[\s\x00]")
_TOKENS = re.compile(r"[\s\x00]+|[^\s\x00]+")
_GAPS = re.compile(r"\s{2,}")


class Run(BaseModel):
    """Neighbouring words with the same mark."""

    model_config = ConfigDict(frozen=True)

    mark: Mark
    text: str


# --- Styles -----------------------------------------------------------------------------


def read_style(style: str) -> dict[str, str]:
    """The declarations of a style attribute, lower case. The last one for a property wins."""
    declarations: dict[str, str] = {}
    for declaration in re.sub(r"/\*.*?\*/", "", style, flags=re.DOTALL).split(";"):
        name, colon, value = declaration.partition(":")
        if colon and name.strip():
            value = " ".join(value.lower().replace("!important", "").split())
            declarations[name.strip().lower()] = re.sub(r"\s*,\s*", ",", value)
    return declarations


def _decoration(style: Mapping[str, str]) -> set[str]:
    return {word for name in _DECORATIONS for word in style.get(name, "").split()}


def is_hidden(style: Mapping[str, str]) -> bool:
    return style.get("display") == "none" or style.get("visibility") in {"hidden", "collapse"}


def mark_of(tag: str, style: Mapping[str, str], around: Mark) -> Mark:
    """The mark for an element's text. Deleted wins, whatever is around it or inside it."""
    decoration = _decoration(style)
    if around == "deleted" or tag in DELETED_TAGS or "line-through" in decoration:
        return "deleted"
    if around == "inserted" or tag == "ins" or {"underline", "double"} <= decoration:
        return "inserted"
    return "plain"


def unknown_styles(tag: str, style: Mapping[str, str]) -> list[str]:
    """What an element's formatting could mean that this module doesn't know, as "name: value"."""
    unknown = ["<u>"] if tag == "u" else []
    for name, value in style.items():
        if name in _DECORATIONS:
            continue
        known = (
            (name == "color" and _BLACK.fullmatch(value))
            or (name in {"background", "background-color"} and _NO_BACKGROUND.fullmatch(value))
            or (name == "display" and (value == "none" or _VISIBLE_DISPLAY.fullmatch(value)))
            or (name == "visibility" and value in {"visible", "hidden", "collapse"})
            or (_LAYOUT.fullmatch(name) and not (name == "font-size" and _ZERO.fullmatch(value)))
        )
        if not known:
            unknown.append(f"{name}: {value}")
    decoration = _decoration(style)
    if "underline" in decoration and not decoration & {"double", "line-through"}:
        unknown.append("text-decoration: underline")
    unknown += [f"text-decoration: {word}" for word in ("overline", "blink") if word in decoration]
    return unknown


# --- Runs -------------------------------------------------------------------------------


def join_runs(runs: Iterable[Run]) -> tuple[Run, ...]:
    """Without empty runs, and with neighbours of the same mark made one."""
    joined: list[Run] = []
    for run in runs:
        if joined and joined[-1].mark == run.mark:
            joined[-1] = Run(mark=run.mark, text=joined[-1].text + run.text)
        elif run.text:
            joined.append(run)
    return tuple(joined)


def even_out(runs: Iterable[Run]) -> tuple[Run, ...]:
    """One space between words, a line break where the filing has ``<br>``, none at the ends.

    Where white space is partly deleted, the space that is left belongs to the part that stays,
    so that leaving the deleted words out never glues two others together.
    """
    evened: list[Run] = []
    gap: Run | None = None
    for run in runs:
        for token in _TOKENS.findall(run.text):
            if not _BLANK.match(token):
                if gap is not None and evened:
                    evened.append(gap)
                gap = None
                evened.append(Run(mark=run.mark, text=token))
                continue
            space = Run(mark=run.mark, text="\n" if LINE_BREAK in token else " ")
            if gap is None or (gap.mark == "deleted" and run.mark != "deleted"):
                gap = space
            elif (gap.mark == "deleted") == (run.mark == "deleted") and space.text == "\n":
                gap = Run(mark=gap.mark, text="\n")
    return join_runs(evened)


def full_text(runs: Iterable[Run]) -> str:
    """Every word, deleted ones included."""
    return "".join(run.text for run in runs)


def current_text(runs: Iterable[Run]) -> str:
    """What the filing says now: everything but the deleted words."""
    kept = "".join(run.text for run in runs if run.mark != "deleted")
    return _GAPS.sub(lambda gap: "\n" if "\n" in gap[0] else " ", kept).strip()
