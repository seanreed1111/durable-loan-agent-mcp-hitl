"""What the main model is told to read of a long filing, after a first look.

Each section comes with who points to it. The list holds ids, names of terms and fixed words from
here, and never a word that the cheaper model wrote.
"""

from collections.abc import Sequence

from loan_desk.mcp_servers.filing_text import harmless
from loan_desk.ports import PassedOn, PassedSection

READ_THESE = "Sections to read:"
_LEFT_OUT = 2_000  # characters of ids, for those that nobody points to
_TOO_LONG = (
    "This is a long filing, and the list of sections to read doesn't fit in here. Read every "
    "section that your notes don't say you are done with. If an earlier filing is a full copy of "
    "the same agreement, see with get_outline whether a section of it is gone, and a term with it."
)


def reading_list(passed_on: PassedOn) -> str:
    count = len(passed_on.sections) + len(passed_on.left_out)
    parts = [
        f"This filing is long, so its {count} sections were looked through before. The program's "
        "own rules and a cheaper model point to the ones listed here. Read each of them instead of "
        "the whole filing, to the last page, and its redline view too where it says so. That look "
        "has decided nothing: whether a section changes a tracked term is for you to say, from its "
        "own words."
    ]
    if passed_on.sections:
        parts.append("\n".join([READ_THESE, *(_line(s, passed_on) for s in passed_on.sections)]))
    else:
        parts.append("They point to none.")
    if passed_on.gone:
        parts.append(
            f"{passed_on.compared_with} has these sections and this filing doesn't: "
            f"{', '.join(map(harmless, passed_on.gone))}. See whether a tracked term was deleted "
            "with them."
        )
    if passed_on.left_out:
        parts.append(
            f"Nobody has found anything in the others: {_ids(passed_on.left_out)}. Read one of "
            "them only if something that you have read refers to it."
        )
    return "\n".join(parts)


def short_reading_list(passed_on: PassedOn, max_length: int) -> str:
    """For a conversation that was shortened."""
    full = reading_list(passed_on)
    if len(full) <= max_length:
        return full
    ids = "\n".join(
        [
            READ_THESE,
            *(
                f"- {harmless(s.section_id)}" + (": has redlines" if "redline" in s.flags else "")
                for s in passed_on.sections
            ),
        ]
    )
    short = (
        "This filing is long. Read these sections of it, unless a note says you are done with "
        f"them, and decide from their own words. {len(passed_on.left_out)} others are left out, "
        f"because nobody has found anything in them.\n{ids}"
    )
    if passed_on.gone:
        short += (
            f"\nAlso see whether a tracked term was deleted with these, which "
            f"{passed_on.compared_with} has and this filing doesn't: "
            f"{', '.join(map(harmless, passed_on.gone))}."
        )
    return short if len(short) <= max_length else _TOO_LONG


def _line(section: PassedSection, passed_on: PassedOn) -> str:
    return f"- {harmless(section.section_id)}: {'; '.join(reasons(section, passed_on))}"


def reasons(section: PassedSection, passed_on: PassedOn) -> Sequence[str]:
    """Why this section is passed on, for the main model and for people."""
    found: list[str] = []
    if section.found_for:
        found.append(f"the first look points to it for {', '.join(section.found_for)}")
    if section.is_unread:
        found.append("the first look didn't read all of it")
    if "redline" in section.flags:
        found.append("has redlines")
    if "differs" in section.flags:
        found.append(f"differs from {passed_on.compared_with}")
    if "amended_since" in section.flags:
        found.append(f"may have been amended after {passed_on.compared_with}")
    if "term_words" in section.flags:
        found.append(f"has the words of {', '.join(section.term_keys)}")
    return found


def _ids(section_ids: Sequence[str]) -> str:
    shown: list[str] = []
    room = _LEFT_OUT
    for section_id in section_ids:
        room -= len(section_id) + 2
        if room < 0:
            return f"{', '.join(shown)} and {len(section_ids) - len(shown)} more"
        shown.append(harmless(section_id))
    return ", ".join(shown)
