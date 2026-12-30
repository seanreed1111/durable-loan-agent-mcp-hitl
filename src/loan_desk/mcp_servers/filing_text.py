"""Filing text as the agent gets it: inside tags, in pages, and without any tags of its own.

A filing is untrusted. Its text always arrives between ``<filing>`` and ``</filing>``, with every
``<`` in it shown as ``&lt;``. So the only tags are the ones from here, and the text can't end early
or pretend that words were deleted. Everything else stays as it is, because the agent has to copy
quotes word for word. ``as_written`` turns its copy back. A ``&lt;`` that is really in the filing
is shown as ``&amp;lt;``, so that it comes back as it was too. The loan book's answers hold quotes
as well, as JSON, and get the same treatment.

The idea is from github.com/seanreed1111/agentic-credit-rag at
09bed911187a9362c2cd767411ea08ad82b63879, format_chunks in tools.py.
"""

import difflib
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from typing import Any, Literal

from loan_desk.filings.redlines import Mark, Run

PAGE_LENGTH = 12_000  # characters of filing text, about 3,000 tokens
Piece = tuple[Mark | Literal["unchanged"], str]  # an unchanged piece holds a number of paragraphs
Paragraph = Sequence[Piece]

_LOOKS_ESCAPED = re.compile(r"&(?=(?:amp;)*lt;)")
_ESCAPED = re.compile(r"&(?:lt;|amp;(?=(?:amp;)*lt;))")
_WORDS = re.compile(r"\S+|\s+")


def harmless(text: str) -> str:
    return _LOOKS_ESCAPED.sub("&amp;", text).replace("<", "&lt;")


def as_written(shown: str) -> str:
    return _ESCAPED.sub(lambda found: "<" if found[0] == "&lt;" else "&", shown)


def in_every_text(change: Callable[[str], str], value: Any) -> Any:
    """The same JSON value with every text in it changed. Names of fields stay."""
    if isinstance(value, str):
        return change(value)
    if isinstance(value, dict):
        return {name: in_every_text(change, item) for name, item in value.items()}
    if isinstance(value, list):
        return [in_every_text(change, item) for item in value]
    return value


def as_it_reads(text: str) -> list[Paragraph]:
    return [[("plain", line)] for line in text.split("\n")]


def as_marked(blocks: Iterable[Iterable[Run]]) -> list[Paragraph]:
    return [[(run.mark, run.text) for run in runs] for runs in blocks]


def pages(paragraphs: Iterable[Paragraph], length: int = PAGE_LENGTH) -> list[str]:
    """Split between paragraphs, or between words in one that is longer than a page.

    A tag is always closed on the page that it opens on, so deleted words are never shown without
    their mark.
    """
    found: list[list[str]] = [[]]
    room = length
    for paragraph in paragraphs:
        for part in _parts(paragraph, length):
            size = sum(len(text) for _, text in part) + 1
            if found[-1] and size > room:
                found.append([])
                room = length
            found[-1].append("".join(_shown(mark, text) for mark, text in part))
            room -= size
    return ["\n".join(page) for page in found]


def _shown(mark: str, text: str) -> str:
    if mark == "unchanged":
        return f'<unchanged paragraphs="{text}"/>'
    return harmless(text) if mark == "plain" else f"<{mark}>{harmless(text)}</{mark}>"


def _parts(paragraph: Paragraph, length: int) -> Iterator[Paragraph]:
    part: list[Piece] = []
    room = length
    for mark, whole in paragraph:
        text = whole
        while len(text) > room:
            space = text.rfind(" ", 1, room)
            if space > 0:
                part.append((mark, text[:space]))
                text = text[space + 1 :]
            elif not part:  # one enormous word
                part.append((mark, text[:room]))
                text = text[room:]
            yield part
            part, room = [], length
        if text:
            part.append((mark, text))
            room -= len(text)
    yield part


def compare(old: Sequence[str], new: Sequence[str]) -> list[Paragraph]:
    """Two versions of a section, paragraph by paragraph, with the changed words marked."""
    shown: list[Paragraph] = []
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for change, i, j, k, n in matcher.get_opcodes():
        if change == "equal":
            shown.append([("unchanged", str(j - i))])
        else:
            shown.append(_compare_words("\n".join(old[i:j]), "\n".join(new[k:n])))
    return shown


def _compare_words(old: str, new: str) -> Paragraph:
    before, after = _WORDS.findall(old), _WORDS.findall(new)
    shown: list[Piece] = []
    deleted = inserted = ""
    # Very common words are left out when looking for matches, which keeps long texts quick.
    for change, i, j, k, n in difflib.SequenceMatcher(None, before, after).get_opcodes():
        same = "".join(before[i:j]) if change == "equal" else ""
        if same.strip():
            shown += [("deleted", deleted), ("inserted", inserted), ("plain", same)]
            deleted = inserted = ""
        else:  # a space between two changes belongs to both
            deleted += "".join(before[i:j])
            inserted += "".join(after[k:n])
    shown += [("deleted", deleted), ("inserted", inserted)]
    return [piece for piece in shown if piece[1]]
