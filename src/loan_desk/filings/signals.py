"""Which sections of a filing may change a tracked term, as far as a program can tell.

A cheaper model that goes through a long filing first can overlook a change, or be talked into it
by the filing, and nobody would hear of it. So these sections are always passed on, whatever that
model says:

- ``redline``: words in it are marked as deleted or inserted.
- ``differs``: the filing is a full copy of the agreement, and the copy before it has this section
  with other words, or not at all.
- ``amended_since``: a filing between the two copies may be about this section. It names its number
  or its heading, or it has an amount, a rate, a date or a term in quotes that is in the section
  too. The new copy may leave an amendment out again, and then it says the same as the old copy.
- ``term_words``: it has the words of a tracked term.

The rules are wide on purpose. A section too many costs a little reading, and one too few can cost a
change. They can't be complete. These two are left to the models:

- a change that doesn't name its term, in a filing that isn't a full copy.
- a full copy that leaves an amendment out again, if that amendment says what it changes in none of
  the ways above, as in "the covenant on ready money is waived".
"""

import hashlib
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet

from loan_desk.filings.outline import PREAMBLE
from loan_desk.filings.redlines import full_text
from loan_desk.filings.textnorm import normalize
from loan_desk.loanbook.models import TermDefinition
from loan_desk.ports import FilingFlags, FilingStore, Flag, FlaggedSection, Section

# A full copy has at least this part of the sections of the copy before it.
_SAME_SECTIONS = 0.5
_WORD = re.compile(r"[^\W\d_]+")
_STEM_LENGTH = 5  # so that "matures" counts for "maturity", and "reports" for "report"
# Words of a term's name that say little by themselves. "Maximum total net leverage ratio" is about
# leverage and ratio, and a covenant seldom has the word "maximum".
_SAYS_LITTLE = frozenset({
    "a", "all", "amount", "an", "and", "applicable", "as", "at", "by", "date", "deadline", "for",
    "in", "is", "level", "max", "maximum", "min", "minimum", "net", "of", "on", "or", "per", "rate",
    "the", "to", "total",
})  # fmt: skip
_NUMBER = r"\d+(?:\.\d+)*|[IVXLC]+(?![A-Za-z])"
_LETTERS = r"(?:\([A-Za-z0-9]{1,4}\))*"  # as in 6.2(a)(iii)
_TO = r"(?:to|through|thru|until|[-\u2010-\u2015])"
_JOINED = rf"(?:\s*(?:[,;&/]|\b(?:and|or|as well as)\b|{_TO}))+\s*(?:(?i:sections?|articles?)\s+)?"
# "Sections 6.2(a), 6.4 and 7 through 9", "Article VI", "\u00a7 7"
_REFERENCE = re.compile(
    rf"(?:(?i:\b(?:sections?|clauses?|paragraphs?|articles?))\s+|\u00a7+\s*)"
    rf"((?:{_NUMBER}){_LETTERS}(?:{_JOINED}(?:{_NUMBER}){_LETTERS})*)"
)
_IN_A_REFERENCE = re.compile(
    rf"(?P<to>{_TO}\s*(?:(?i:sections?|articles?)\s+)?)?(?P<number>{_NUMBER})"
)
_DOTTED = re.compile(r"(?<![\d.])\d+(?:\.\d+)+(?!\d)")
_ATTACHMENT = re.compile(
    r"(?i:\b(exhibit|annex|appendix|schedule))\s+([A-Z](?:-\d+)?|[IVX]+|\d+(?:\.\d+)*)(?![\w.]*\w)"
)
_KINDS = frozenset({"section", "article", "clause", "paragraph", "exhibit", "annex", "schedule"})
_NUMERAL = re.compile(r"\b(?:[IVXLC]{1,5}|[A-Z])\b", re.IGNORECASE)  # of an annex
_MONTH = (
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December)"
)
_FIGURE = re.compile(
    rf"\$ ?\d[\d,]*(?:\.\d+)?|\d+(?:\.\d+)? ?%|\d+(?:\.\d+)? ?(?:to|:) ?1(?:\.0+)?(?!\.?\d)"
    rf"|{_MONTH} \d{{1,2}}, \d{{4}}"
)
_ZEROS = re.compile(r"(?:\.|(\.\d*[1-9]))0+(?!\d)")  # 3.50 is 3.5, and 1.00 is 1
# Between any two quotes, so that a stray one doesn't hide those after it
_IN_QUOTES = re.compile(r'(?="([^"]{2,80})")')
_UNITS = (
    "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
    "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen",
)  # fmt: skip
_TENS = ("twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
_IN_WORDS = {word: i for i, word in enumerate(_UNITS, start=1)} | {
    word: 10 * i for i, word in enumerate(_TENS, start=2)
}
_SPELLED = rf"(?:(?:{'|'.join(_TENS)})(?:[\s-]+(?:{'|'.join(_UNITS[:9])}))?|{'|'.join(_UNITS)})\b"
_SPELLED_OUT = re.compile(rf"\b{_SPELLED}(?:\s+point\s+{_SPELLED})*", re.IGNORECASE)
_ROMAN = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}
_Number = tuple[int, ...]


async def flags_of(
    store: FilingStore, loan_id: str, document_id: str, terms: Sequence[TermDefinition]
) -> FilingFlags:
    """An unknown filing has no sections."""
    earlier: list[tuple[str, Sequence[Section]]] = []
    for filing in await store.list_filings(loan_id):
        sections = await store.list_sections(loan_id, filing.document_id)
        if filing.document_id == document_id:
            return flag(sections, earlier, terms)
        earlier.append((filing.document_id, sections))
    return flag((), (), terms)


def flag(
    sections: Sequence[Section],
    earlier: Sequence[tuple[str, Sequence[Section]]],
    terms: Sequence[TermDefinition],
) -> FilingFlags:
    """``earlier`` are the loan's filings before this one, in filing order."""
    copy = _copy_before(sections, earlier)
    words = {term.term_key: _names_of(term) for term in terms}
    changed: set[int] = set()
    gone: Sequence[str] = ()
    amended: set[int] = set()
    if copy is not None:
        changed, gone = _compare(earlier[copy][1], sections)
        between = [section for _, those in earlier[copy + 1 :] for section in those]
        texts = [text for section in between for text in (section.text, _with_redlines(section))]
        amended = _named_in(texts, sections) | _spoken_of_in(texts, sections)
    return FilingFlags(
        fingerprint=_sha256(sections, terms),
        compared_with=None if copy is None else earlier[copy][0],
        sections=tuple(
            _flag(section, words, differs=i in changed, is_amended=i in amended)
            for i, section in enumerate(sections)
        ),
        gone=tuple(gone),
    )


def _flag(
    section: Section,
    words: Mapping[str, Sequence[AbstractSet[str]]],
    *,
    differs: bool,
    is_amended: bool,
) -> FlaggedSection:
    everything = _with_redlines(section)
    stems = _stems(f"{section.heading}\n{everything}")
    term_keys = tuple(key for key, names in words.items() if any(name <= stems for name in names))
    flags: dict[Flag, bool] = {
        "redline": any(run.mark != "plain" for runs in section.blocks for run in runs),
        "differs": differs,
        "amended_since": is_amended,
        "term_words": bool(term_keys),
    }
    return FlaggedSection(
        section_id=section.section_id,
        length=len(everything),
        flags=tuple(name for name, is_set in flags.items() if is_set),
        term_keys=term_keys,
    )


def _with_redlines(section: Section) -> str:
    """Its text with the deleted words."""
    return "\n".join(full_text(runs) for runs in section.blocks)


def _compare(old: Sequence[Section], new: Sequence[Section]) -> tuple[set[int], Sequence[str]]:
    """Which of the new sections the old copy doesn't have with the same words, by position, and
    which of the old ones are gone. Two sections can have one number. Then each counts once."""
    left: dict[str, list[Section]] = {}
    for section, place in zip(old, _places(old), strict=True):
        left.setdefault(place, []).append(section)
    changed: set[int] = set()
    unmatched: dict[str, int] = {}
    for i, (section, place) in enumerate(zip(new, _places(new), strict=True)):
        text, there = normalize(section.text), left.get(place, [])
        same = next((each for each in there if normalize(each.text) == text), None)
        if same is None:
            changed.add(i)
            unmatched[place] = unmatched.get(place, 0) + 1
        else:
            there.remove(same)
    gone = [
        section.section_id
        for place, those in left.items()
        if len(those) > unmatched.get(place, 0)
        for section in those
    ]
    return changed, gone


def _places(sections: Sequence[Section]) -> Sequence[str]:
    """What to compare each section with. A copy can be an exhibit of an amendment, and then its
    ids start with the exhibit's, so that is left out. An annex of the agreement has numbers of its
    own, and keeps its name."""
    groups: dict[str, set[str]] = {}
    for section in sections:
        groups.setdefault(_group(section.section_id), set()).add(_number(section.section_id))
    body = max(groups, key=lambda name: len(groups[name]), default="")
    return [
        _number(section.section_id)
        if _group(section.section_id) == body
        else section.section_id.partition("~")[0]
        for section in sections
    ]


def _group(section_id: str) -> str:
    """The exhibit or annex that it is in, or nothing."""
    return section_id.rpartition("/")[0].partition("~")[0]


def _number(section_id: str) -> str:
    """The section's own number. The second section with one number ends in ~2."""
    return section_id.rpartition("/")[2].partition("~")[0]


def _copy_before(
    sections: Sequence[Section], earlier: Sequence[tuple[str, Sequence[Section]]]
) -> int | None:
    """Where the newest full copy of the agreement is, if this filing is one as well. The first
    filing is the agreement itself. A long amendment has the numbers of a short agreement, but not
    its headings."""
    if not earlier:
        return None
    agreement = earlier[0][1]
    if not _has_most_of(_numbers(agreement), _numbers(sections)):
        return None
    wanted = _headings(agreement)
    copies = [i for i, (_, those) in enumerate(earlier) if _has_most_of(wanted, _headings(those))]
    return copies[-1]  # the agreement itself is always one


def _numbers(sections: Iterable[Section]) -> set[str]:
    return {_number(section.section_id) for section in sections} - {PREAMBLE}


def _headings(sections: Iterable[Section]) -> set[str]:
    return {
        f"{_number(section.section_id)} {normalize(section.heading).casefold()}"
        for section in sections
        if _number(section.section_id) != PREAMBLE
    }


def _has_most_of(agreement: Collection[str], found: Collection[str]) -> bool:
    shared = sum(each in found for each in agreement)
    return bool(agreement) and shared >= _SAME_SECTIONS * len(agreement)


def _named_in(texts: Iterable[str], sections: Sequence[Section]) -> set[int]:
    """Which of these sections the texts name, by position. "Section 6.2" also stands for 6.2.1 and
    for 6, and "Article VI" for all that begin with a 6. Amounts can look like a section. That does
    no harm."""
    named: set[_Number] = set()
    ranges: list[tuple[_Number, _Number]] = []
    attachments: set[str] = set()
    for text in map(_in_digits, texts):
        named |= {_as_numbers(found) for found in _DOTTED.findall(text)}
        attachments |= {f"{kind}-{number}".casefold() for kind, number in _ATTACHMENT.findall(text)}
        for reference in _REFERENCE.findall(text):
            last: _Number = ()
            for found in _IN_A_REFERENCE.finditer(reference):
                number = _as_numbers(found["number"])
                named.add(number)
                if found["to"] and last:
                    ranges.append((last, number))
                last = number
    found_here: set[int] = set()
    for i, section in enumerate(sections):
        own = _as_numbers(_number(section.section_id).removeprefix("article-"))
        is_named = bool(own) and any(name[: len(own)] == own[: len(name)] for name in named if name)
        is_between = bool(own) and any(
            first <= own and own[: len(last)] <= last for first, last in ranges
        )
        inside = {_group(section.section_id), _number(section.section_id)}
        if is_named or is_between or inside & attachments:
            found_here.add(i)
    return found_here


def _spoken_of_in(texts: Iterable[str], sections: Sequence[Section]) -> set[int]:
    """Which of these sections the texts may be about without their number, by position: a paragraph
    has all the telling words of the heading, or both have a figure or a term in quotes."""
    paragraphs = [stems for text in texts for line in text.split("\n") if (stems := _stems(line))]
    marks = {mark for text in texts for mark in _marks_in(text)}
    found: set[int] = set()
    for i, section in enumerate(sections):
        heading = _telling_words(_NUMERAL.sub("", section.heading), _KINDS)
        is_headed = section.section_id != PREAMBLE and bool(heading)
        if (is_headed and any(heading <= paragraph for paragraph in paragraphs)) or (
            marks & _marks_in(section.text)
        ):
            found.add(i)
    return found


def _marks_in(text: str) -> set[str]:
    """Amounts, rates, ratios, dates and terms in quotes, each written in one way."""
    found = _FIGURE.findall(plain := normalize(text)) + _IN_QUOTES.findall(plain)
    return {
        _ZEROS.sub(r"\1", re.sub(r"[\s,]|[.;]$", "", m)).replace(":", "to").casefold()
        for m in found
    }


def _in_digits(text: str) -> str:
    """With "six point two" as 6.2. Words that only look like a section's number do no harm."""

    def digits(found: re.Match[str]) -> str:
        parts = re.split(r"\s+point\s+", found[0].casefold())
        return ".".join(str(sum(_IN_WORDS[w] for w in re.split(r"[\s-]+", p))) for p in parts)

    return _SPELLED_OUT.sub(digits, text)


def _as_numbers(number: str) -> _Number:
    """6.2 as (6, 2), and VI as (6,). Nothing if it is neither."""
    parts = number.split(".")
    if all(part.isdecimal() for part in parts):
        return tuple(int(part) for part in parts)
    digits = [_ROMAN.get(letter) for letter in number.upper()]
    values = [digit for digit in digits if digit is not None]
    if not values or len(values) < len(digits):
        return ()
    return (
        sum(-value if values[i + 1 : i + 2] > [value] else value for i, value in enumerate(values)),
    )


def _names_of(term: TermDefinition) -> Sequence[AbstractSet[str]]:
    """What a term is called: the words of its label, or those of its key. A section has to have all
    the words of one of the two."""
    found: list[frozenset[str]] = []
    for name in (term.label, term.term_key.replace("_", " ").replace("-", " ")):
        if telling := _telling_words(name):
            found.append(telling)
    return found


def _telling_words(name: str, to_leave_out: AbstractSet[str] = frozenset()) -> frozenset[str]:
    """The stems of the words that say what it is about, or of all if none does."""
    words = [w for word in _WORD.findall(name) if (w := word.casefold()) not in to_leave_out]
    telling = [word for word in words if word not in _SAYS_LITTLE] or words
    return frozenset(word[:_STEM_LENGTH] for word in telling)


def _stems(text: str) -> set[str]:
    """Also with words that a hyphen parts joined, as in "pre-payment"."""
    plain = normalize(text).casefold()
    joined = re.sub(r"(?<=\w)[-\u2010-\u2015](?=\w)", "", plain)
    return {word[:_STEM_LENGTH] for form in (plain, joined) for word in _WORD.findall(form)}


def _sha256(sections: Sequence[Section], terms: Sequence[TermDefinition]) -> str:
    """Of the words and their marks, section by section, and of what is looked for."""
    digest = hashlib.sha256()
    for part in (*sections, *terms):
        digest.update(part.model_dump_json().encode())
        digest.update(b"\n")
    return digest.hexdigest()
