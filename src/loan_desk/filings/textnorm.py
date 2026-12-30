"""Evens out characters that look the same, or like nothing, but don't match each other.

Adapted from github.com/seanreed1111/credit-agreement-rag (MIT) at
0df65b905477fabc803207b38eea8bbde0b7d0e0, src/credit_agreement_rag/textnorm.py.
"""

import re

_QUOTES = str.maketrans(
    {
        "\N{LEFT SINGLE QUOTATION MARK}": "'",
        "\N{RIGHT SINGLE QUOTATION MARK}": "'",
        "\N{SINGLE LOW-9 QUOTATION MARK}": "'",
        "\N{SINGLE HIGH-REVERSED-9 QUOTATION MARK}": "'",
        "\N{LEFT DOUBLE QUOTATION MARK}": '"',
        "\N{RIGHT DOUBLE QUOTATION MARK}": '"',
        "\N{DOUBLE LOW-9 QUOTATION MARK}": '"',
        "\N{DOUBLE HIGH-REVERSED-9 QUOTATION MARK}": '"',
    }
)
_INVISIBLE = str.maketrans(
    dict.fromkeys(
        (
            "\N{ZERO WIDTH SPACE}",
            "\N{ZERO WIDTH NON-JOINER}",
            "\N{ZERO WIDTH JOINER}",
            "\N{WORD JOINER}",
            "\N{ZERO WIDTH NO-BREAK SPACE}",
            "\N{SOFT HYPHEN}",
        )
    )
)
_SPACE = re.compile(r"\s+")


def drop_invisible(text: str) -> str:
    """Without characters nobody can see. One inside a word would keep a quote from matching."""
    return text.translate(_INVISIBLE)


def normalize(text: str) -> str:
    """Straight quotes and single ordinary spaces, for recognising headings. Case is kept."""
    return _SPACE.sub(" ", drop_invisible(text).translate(_QUOTES)).strip()
