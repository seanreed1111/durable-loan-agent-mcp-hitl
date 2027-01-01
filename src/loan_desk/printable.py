"""Makes text that somebody else wrote fit to be shown to a person.

It can come from a filing, from the agent or from another person. Control codes could do things to a
terminal, and invisible characters, such as those that turn the direction of writing round, could
make a value read differently from what it is.
"""

import unicodedata

# Unicode counts these as letters, marks or symbols, and yet nothing shows.
_BLANK = frozenset("\u034f\u115f\u1160\u17b4\u17b5\u2800\u3164\uffa0")


def printable(raw: object) -> str:
    """One line of visible text: no control codes and no invisible characters."""
    visible = (
        " " if character.isspace() else character
        for character in str(raw)
        if character.isspace() or not _is_invisible(character)
    )
    return " ".join("".join(visible).split())


def looks_of(name: str) -> str:
    """The same for two names that a person would take for one."""
    return printable(unicodedata.normalize("NFKC", printable(name))).casefold()


def _is_invisible(character: str) -> bool:
    return (
        unicodedata.category(character).startswith("C")
        or character in _BLANK
        or "\ufe00" <= character <= "\ufe0f"
        or "\U000e0100" <= character <= "\U000e01ef"
    )
