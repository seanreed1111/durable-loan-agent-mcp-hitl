"""The ``desk`` command. ``main()`` is the only place this entry point reads configuration."""

import argparse
import sys
from collections.abc import Sequence

from pydantic import ValidationError

from loan_desk import __version__
from loan_desk.settings import Settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="desk",
        description="Loan amendment desk: an agent proposes changes, a named person approves them. "
        "In progress: there are no commands yet.",
    )
    parser.add_argument("--version", action="version", version=f"desk {__version__}")
    return parser


def format_settings_error(error: ValidationError) -> str:
    """Name each bad setting without repeating its value, which could be a secret."""
    lines = [
        f"  DESK_{'.'.join(str(part) for part in item['loc']).upper()}: {item['msg']}"
        for item in error.errors(include_input=False, include_url=False)
    ]
    return "\n".join(["desk: these settings can't be used:", *lines])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    parser.parse_args(argv)
    try:
        Settings()  # no command uses it yet, but a bad setting should fail at start-up
    except ValidationError as error:
        print(format_settings_error(error), file=sys.stderr)
        return 2
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
