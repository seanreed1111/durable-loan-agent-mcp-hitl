"""Makes text that somebody else wrote fit to be shown to a person.

It can come from a filing or from the agent. Control codes could do things to a terminal, and
invisible characters, such as those that turn the direction of writing round, could make a value
read differently from what it is.
"""

import unicodedata


def printable(raw: object) -> str:
    """One line of visible text: no control codes and no invisible formatting characters."""
    visible = (
        " " if character.isspace() else character
        for character in str(raw)
        if character.isspace() or not unicodedata.category(character).startswith("C")
    )
    return " ".join("".join(visible).split())
