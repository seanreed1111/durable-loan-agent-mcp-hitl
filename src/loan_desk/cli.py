"""The ``desk`` command. ``main()`` is the only place this entry point reads configuration."""

import argparse
import asyncio
import datetime as dt
import sys
import tomllib
from collections.abc import AsyncGenerator, Callable, Coroutine, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy.exc import OperationalError, ProgrammingError

from loan_desk import __version__, demo
from loan_desk.agent.scripted import ScriptedAgent, read_script
from loan_desk.clock import EASTERN, SystemClock
from loan_desk.db import MissingPassword, migrate, open_engine
from loan_desk.filings.html_files import HtmlFileFilings
from loan_desk.loan_file import read_loan_file
from loan_desk.loanbook.models import Refused
from loan_desk.loanbook.seed import SeedConflict, seed_loan
from loan_desk.loanbook.service import PostgresLoanBook
from loan_desk.settings import Settings

TINY_LOAN = Path("loans/tiny-loan.toml")
TINY_LOAN_SCRIPT = Path("loans/tiny-loan-agent-script.toml")

Command = Callable[[Settings, argparse.Namespace], Coroutine[None, None, None]]


# --- Commands ---------------------------------------------------------------------------


async def db_migrate(settings: Settings, _: argparse.Namespace) -> None:
    await migrate(settings)
    print("The database is up to date.")


async def loan_seed(settings: Settings, args: argparse.Namespace) -> None:
    loan_file = read_loan_file(args.file)
    async with open_engine(settings, "desk_owner") as engine:
        is_new = await seed_loan(engine, loan_file)
    loan_id = loan_file.loan.loan_id
    print(f"Added {loan_id}." if is_new else f"{loan_id} is already there. Nothing changed.")


@asynccontextmanager
async def _open_loan_book(
    settings: Settings, filings: HtmlFileFilings
) -> AsyncGenerator[PostgresLoanBook]:
    async with open_engine(settings, "loanbook_app") as engine:
        yield PostgresLoanBook(
            engine, filings, SystemClock(), allows_self_approval=settings.allows_self_approval
        )


async def loan_terms(settings: Settings, args: argparse.Namespace) -> None:
    async with _open_loan_book(settings, HtmlFileFilings(read_loan_file(TINY_LOAN))) as loan_book:
        loans = [loan for loan in await loan_book.list_loans() if args.loan in (None, loan.loan_id)]
        if not loans:
            raise Refused("not_found", "There is no such loan yet. `desk loan seed FILE` adds one.")
        for loan in loans:
            await demo.show_terms(loan_book, loan, args.as_of, print)


async def demo_run(settings: Settings, args: argparse.Namespace) -> None:
    loan_file = read_loan_file(TINY_LOAN)
    filings = HtmlFileFilings(loan_file)
    async with _open_loan_book(settings, filings) as loan_book:
        agent = ScriptedAgent(read_script(TINY_LOAN_SCRIPT), filings, loan_book)
        await demo.run_agent(agent, demo.typed_actor(args.name), loan_file.loan.loan_id, print)


async def demo_review(settings: Settings, args: argparse.Namespace) -> None:
    loan_file = read_loan_file(TINY_LOAN)
    async with _open_loan_book(settings, HtmlFileFilings(loan_file)) as loan_book:
        await demo.review(
            loan_book,
            demo.typed_actor(args.name),
            loan_file.loan.loan_id,
            input,
            print,
            allows_self_approval=settings.allows_self_approval,
        )


# --- Arguments --------------------------------------------------------------------------


def _name(raw: str) -> str:
    name = demo.printable(raw)
    if not 1 <= len(name) <= 100:
        raise argparse.ArgumentTypeError("write a name of 1 to 100 characters")
    return name


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="desk",
        description="Loan amendment desk: an agent proposes changes, a named person approves them.",
    )
    parser.add_argument("--version", action="version", version=f"desk {__version__}")
    groups = parser.add_subparsers(title="commands", metavar="COMMAND")

    db = groups.add_parser("db", help="the database").add_subparsers(required=True, metavar="...")
    command = db.add_parser("migrate", help="create or update the tables; safe to repeat")
    command.set_defaults(run=db_migrate)

    loan = groups.add_parser("loan", help="loans and their terms").add_subparsers(
        required=True, metavar="..."
    )
    command = loan.add_parser("seed", help="add a loan from a TOML file; safe to repeat")
    command.add_argument("file", type=Path, metavar="FILE", help=f"for example {TINY_LOAN}")
    command.set_defaults(run=loan_seed)
    command = loan.add_parser("terms", help="show the approved terms, their approver and source")
    command.add_argument("--loan", metavar="ID", help="one loan (default: every loan)")
    command.add_argument(
        "--as-of",
        type=dt.date.fromisoformat,
        default=dt.datetime.now(EASTERN).date(),
        metavar="YYYY-MM-DD",
        help="the terms on this date (default: today)",
    )
    command.set_defaults(run=loan_terms)

    tiny = groups.add_parser("demo", help="one invented loan, end to end").add_subparsers(
        required=True, metavar="..."
    )
    command = tiny.add_parser("run", help="the scripted agent proposes changes; free")
    command.add_argument(
        "--as",
        dest="name",
        type=_name,
        default="Alice",
        metavar="NAME",
        help="who starts the job (default: Alice)",
    )
    command.set_defaults(run=demo_run)
    command = tiny.add_parser("review", help="approve or reject what the agent proposed")
    command.add_argument(
        "--as",
        dest="name",
        type=_name,
        required=True,
        metavar="NAME",
        help="who decides; not the person who started the job",
    )
    command.set_defaults(run=demo_review)
    return parser


# --- Start-up ---------------------------------------------------------------------------


def format_settings_error(error: ValidationError) -> str:
    """Name each bad setting without repeating its value, which could be a secret."""
    lines = [
        f"  DESK_{'.'.join(str(part) for part in item['loc']).upper()}: {item['msg']}"
        for item in error.errors(include_input=False, include_url=False)
    ]
    return "\n".join(["desk: these settings can't be used:", *lines])


def _run(command: Command, settings: Settings, args: argparse.Namespace) -> int:
    """Run one command. Problems a person can fix are explained instead of raised."""
    try:
        asyncio.run(command(settings, args))
        return 0
    except demo.ReviewStopped:
        print("Stopped. What you recorded is kept, and the rest still waits.")
        return 0
    except (EOFError, KeyboardInterrupt):
        problem = "stopped before the end. What you recorded is kept, and the rest still waits."
    except Refused as refused:
        problem = f"refused ({refused.code}): {refused}"
    except (MissingPassword, SeedConflict) as error:
        problem = str(error)
    except FileNotFoundError as error:
        problem = f"can't find {error.filename}. Run desk from the top folder of the repo."
    except (tomllib.TOMLDecodeError, ValidationError) as error:
        problem = f"a loan file has a mistake in it: {error}"
    except OperationalError:
        problem = (
            f"can't sign in to Postgres at {settings.db_host}:{settings.db_port}. "
            "Start it and set it up with: docker compose run --build --rm migrate"
        )
    except ProgrammingError as error:
        if getattr(error.orig, "sqlstate", None) not in {"3F000", "42P01", "42883"}:
            raise
        problem = "the tables are missing. Run: docker compose run --build --rm migrate"
    print(f"desk: {problem}", file=sys.stderr)
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        settings = Settings()
    except ValidationError as error:
        print(format_settings_error(error), file=sys.stderr)
        return 2
    if "run" not in args:
        parser.print_help()
        return 0
    return _run(args.run, settings, args)


if __name__ == "__main__":
    sys.exit(main())
