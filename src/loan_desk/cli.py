"""The ``desk`` command. ``main()`` is the only place this entry point reads configuration."""

import argparse
import asyncio
import contextlib
import datetime as dt
import errno
import re
import signal
import sys
import tomllib
from collections.abc import Callable, Coroutine, Generator, Sequence
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.exc import OperationalError, ProgrammingError

from loan_desk import __version__, demo
from loan_desk.agent.options import ModelConnection, ServerUrls
from loan_desk.agent.router import router_of
from loan_desk.agent.runner import AgentStopped, SdkAgentRunner
from loan_desk.agent.screening import SdkScreener
from loan_desk.agent.scripted import ScriptedModel, read_script
from loan_desk.agent.scripted_api import ScriptedApi
from loan_desk.api.app import serve_api
from loan_desk.api.session import Sessions
from loan_desk.audit.show import AuditProblem, show_calls, show_check, show_trace
from loan_desk.audit.trace import calls_of_job, trace_term
from loan_desk.audit.verify import check_log
from loan_desk.auth.oauth_apps import sign_ins_of
from loan_desk.auth.verifier import KeycloakRefuses, KeycloakUnreachable
from loan_desk.clock import EASTERN, SystemClock
from loan_desk.db import MissingPassword, database_url, migrate, open_engine
from loan_desk.filings.inspection import find_files, inspect_files
from loan_desk.filings.load import load_filings, read_filings
from loan_desk.filings.parsing import UnreadableFiling
from loan_desk.jobs.decisions import deliver, of_ended_jobs, store
from loan_desk.jobs.faults import Faults
from loan_desk.jobs.filing_loop import FilingLoop, Routing
from loan_desk.jobs.queue import ProcrastinateQueue, work
from loan_desk.jobs.reconciler import Reconciler
from loan_desk.jobs.sign_ins import find_person
from loan_desk.jobs.spend import SpendLimits
from loan_desk.jobs.steps import MemoryJobRecord
from loan_desk.jobs.usage_show import show_usage, usage_of
from loan_desk.jobs.worker import JobWorker
from loan_desk.loan_file import read_loan_file
from loan_desk.loanbook.models import Actor, ChangeSet, Decision, DecisionResult, Refused
from loan_desk.loanbook.seed import SeedConflict, seed_loan
from loan_desk.logs import configure_logging
from loan_desk.mcp_client import McpApprovalBook, McpFilings, McpJobBook, ToolCallFailed
from loan_desk.mcp_servers.serving import open_loan_book, serve_filings, serve_loan_book
from loan_desk.ports import RoleMissing, SignInNeeded, TokenSource
from loan_desk.settings import MissingSecret, Settings

DEMO_ANALYST = "alice"
TINY_LOAN = Path("loans/tiny-loan.toml")
TINY_LOAN_SCRIPT = Path("loans/tiny-loan-agent-script.toml")
FERRY_LOAN_SCRIPT = Path("loans/ferry-loan-agent-script.toml")  # the one with a question


Command = Callable[[Settings, argparse.Namespace], Coroutine[None, None, None]]


# --- Commands ---------------------------------------------------------------------------


async def db_migrate(settings: Settings, _: argparse.Namespace) -> None:
    await migrate(settings)
    print("The database is up to date.")


async def loan_seed(settings: Settings, args: argparse.Namespace) -> None:
    loan_file = read_loan_file(args.file)
    loan_id = loan_file.loan.loan_id
    filings = read_filings(loan_file)
    async with open_engine(settings, "desk_owner") as engine:
        is_new = await seed_loan(engine, loan_file)
        print(f"Added {loan_id}." if is_new else f"{loan_id} is already there.")
        outcomes = list((await load_filings(engine, loan_id, filings)).values())
    if added := outcomes.count("added"):
        print(f"Filings added: {added}.")
    if again := outcomes.count("read_again"):
        print(f"Filings read again, because the parser has changed: {again}.")
    if not (is_new or added or again):
        print("Nothing changed.")


async def filings_inspect(_: Settings, args: argparse.Namespace) -> None:
    files = find_files(args.path)
    if not files:
        raise UnreadableFiling("there are no .htm or .html files there.")
    if not inspect_files(files, print, lists_sections=args.sections):
        raise UnreadableFiling("some files can't be read. The list above says why.")


async def loan_terms(settings: Settings, args: argparse.Namespace) -> None:
    async with open_loan_book(settings) as loan_book:
        loans = [loan for loan in await loan_book.list_loans() if args.loan in (None, loan.loan_id)]
        if not loans:
            raise Refused("not_found", "There is no such loan yet. `desk loan seed FILE` adds one.")
        for loan in loans:
            await demo.show_terms(loan_book, loan, args.as_of, print)


async def audit_show(settings: Settings, args: argparse.Namespace) -> None:
    async with open_engine(settings, "loanbook_app") as engine:  # the one that may read the log
        if args.job is not None:
            show_calls(args.job, await calls_of_job(engine, args.job), print)
        else:
            show_trace(await trace_term(engine, args.term_version), print)


async def audit_verify(settings: Settings, args: argparse.Namespace) -> None:
    async with open_engine(settings, "loanbook_app") as engine:
        show_check(await check_log(engine, args.expect_last_hash), args.expect_last_hash, print)


async def usage_show(settings: Settings, args: argparse.Namespace) -> None:
    show_usage(await usage_of(settings, args.job), print)


class WrongPort(Exception):
    """People couldn't sign in there."""


async def serve(settings: Settings, args: argparse.Namespace) -> None:
    configure_logging()
    is_api_elsewhere = args.server is serve_api and args.port not in (None, settings.api_port)
    if is_api_elsewhere and args.container_name is None:  # Compose publishes it at the right one
        raise WrongPort(
            "The port of the job API is part of the address that Keycloak sends people back to. "
            f"Put DESK_API_PORT={args.port} in .env, and start Keycloak again."
        )
    async with args.server(settings, args.port, args.container_name) as url:
        reach = "its Compose network" if args.container_name else "this computer"
        print(f"Listening on {url}, for {reach} only. Ctrl-C stops it.", flush=True)
        with _stops_when_told():
            await asyncio.Event().wait()
    print("Stopped.")


async def worker(settings: Settings, _: argparse.Namespace) -> None:
    configure_logging()
    with _scripted_model() as model:
        await run_worker(settings, model)
    print("Stopped.")


async def run_worker(settings: Settings, model: ModelConnection) -> None:
    """Run jobs, and look for those that a dead worker has left, until told to stop."""
    limits = SpendLimits.of(settings, SystemClock())
    faults = Faults.of(settings)
    queue = ProcrastinateQueue()
    silent_after = settings.worker_stalled_after_seconds
    async with open_engine(settings, "desk_worker") as engine:
        sign_ins = sign_ins_of(settings, "desk-agent", engine).of
        agent = SdkAgentRunner(
            model,
            ServerUrls(filings=settings.filings_url, loan_book=settings.loanbook_url),
            sign_ins,
            working_folder=settings.agent_folder,
            compact_window=settings.compact_window_tokens,
            faults=faults,
        )
        jobs = JobWorker(
            engine,
            queue,
            agent,
            lambda job: McpJobBook(settings.loanbook_url, sign_ins(job.person), job.job_id),
            lambda job: McpFilings(settings.filings_url, sign_ins(job.person), job.job_id),
            limits,
            max_attempts=settings.step_max_attempts,
            skips_checkpoints=settings.skips_checkpoints,
            faults=faults,
            routing=_routing(settings, model, settings.filings_url, sign_ins, faults),
        )
        reconciler = Reconciler(
            engine, queue, silent_after=silent_after, every=settings.seconds_between_looks
        )
        print("Waiting for jobs. Ctrl-C stops the worker.", flush=True)
        with _stops_when_told():
            looking = asyncio.create_task(reconciler.run_forever())
            try:
                await work(
                    database_url(settings, "desk_worker"),
                    run=jobs.run,
                    withdraw=jobs.withdraw,
                    heartbeat_seconds=settings.worker_heartbeat_seconds,
                    silent_after=silent_after,
                )
            finally:
                looking.cancel()
                await asyncio.gather(looking, return_exceptions=True)


def _routing(
    settings: Settings,
    model: ModelConnection,
    filings_url: str,
    sign_ins: Callable[[Actor], TokenSource],
    faults: Faults | None = None,
) -> Routing:
    router = router_of(settings)
    if not settings.uses_model_routing:
        return Routing(router)
    screener = SdkScreener(
        model,
        filings_url,
        sign_ins,
        working_folder=settings.agent_folder,
        faults=faults,
    )
    return Routing(router, screener, settings.screen_stop_tokens)


@contextlib.contextmanager
def _stops_when_told() -> Generator[None]:
    """Ctrl-C arrives as a cancellation, and here so does the SIGTERM that Docker sends. For a
    program that runs until then, it is the ordinary way to stop."""
    task = asyncio.current_task()
    assert task is not None
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        with contextlib.suppress(asyncio.CancelledError):
            yield
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


@contextlib.contextmanager
def _scripted_model() -> Generator[ModelConnection]:
    scripts = [read_script(path) for path in (TINY_LOAN_SCRIPT, FERRY_LOAN_SCRIPT)]
    with ScriptedApi(ScriptedModel(*scripts)) as api:
        yield ModelConnection(base_url=api.url, api_key="sk-ant-FAKEFAKEFAKE-scripted-model")


async def demo_run(settings: Settings, _: argparse.Namespace) -> None:
    """Start both servers and the scripted model, and run the agent against them."""
    loan_id = read_loan_file(TINY_LOAN).loan.loan_id
    async with open_engine(settings, "desk_api") as engine:
        alice = await find_person(engine, DEMO_ANALYST)
        if alice is None:
            raise _not_signed_in(settings, DEMO_ANALYST)
        sign_ins = sign_ins_of(settings, "desk-agent", engine).of
        sign_in = sign_ins(alice)
        await sign_in.token("loanbook")  # so that a problem with it shows before anything starts
        with _scripted_model() as model:
            await _run_the_demo(settings, model, alice, sign_in, loan_id)


async def _run_the_demo(
    settings: Settings, model: ModelConnection, alice: Actor, sign_in: TokenSource, loan_id: str
) -> None:
    async with serve_filings(settings) as filings, serve_loan_book(settings) as loan_book:
        if not await McpFilings(filings, sign_in).list_filings(loan_id):
            raise Refused(
                "not_found",
                f"The database has no filings for {loan_id}. "
                f"`desk loan seed {TINY_LOAN}` adds a loan with its filings.",
            )
        agent = SdkAgentRunner(
            model,
            ServerUrls(filings=filings, loan_book=loan_book),
            lambda _: sign_in,
            working_folder=settings.agent_folder,
            compact_window=settings.compact_window_tokens,
        )
        job_id = demo.demo_job_id(loan_id)
        loop = FilingLoop(
            agent,
            McpJobBook(loan_book, sign_in, job_id),
            McpFilings(filings, sign_in, job_id),
            MemoryJobRecord(),
            max_attempts=settings.step_max_attempts,
            routing=_routing(settings, model, filings, lambda _: sign_in),
        )
        await demo.run_agent(loop, alice, loan_id, print)


async def demo_review(settings: Settings, args: argparse.Namespace) -> None:
    async with open_engine(settings, "desk_api") as engine:
        session = await Sessions(engine, settings.tokens_key("desk-web")).newest_of(args.name)
        if session is None:
            raise _not_signed_in(settings, args.name)
        web = sign_ins_of(settings, "desk-web", engine, account=session.session_key)
        sign_in = web.of(session.person)
        approver = (await sign_in.token("loanbook")).actor
        async with serve_loan_book(settings) as loan_book:
            book = McpApprovalBook(loan_book, sign_in)

            async def decide(change_set: ChangeSet, decision: Decision) -> DecisionResult:
                """As the pages do it, so that the job goes on by itself here too."""
                stored = await store(
                    engine, session.person, session.session_key, change_set, decision
                )
                return await deliver(engine, ProcrastinateQueue(), stored, book)

            await demo.review(
                book,
                decide,
                lambda change_sets: of_ended_jobs(engine, change_sets),
                approver,
                read_loan_file(TINY_LOAN).loan.loan_id,
                input,
                print,
                allows_self_approval=settings.allows_self_approval,
            )


def _not_signed_in(settings: Settings, name: str) -> SignInNeeded:
    return SignInNeeded(f"{name} isn't signed in. Sign in as {name} at {settings.desk_url}")


# --- Arguments --------------------------------------------------------------------------


def _name(raw: str) -> str:
    name = demo.printable(raw)
    if not 1 <= len(name) <= 100:
        raise argparse.ArgumentTypeError("write a name of 1 to 100 characters")
    return name


def _port(raw: str) -> int:
    if not raw.isdecimal() or int(raw) > 65535:
        raise argparse.ArgumentTypeError("write a port from 0 to 65535")
    return int(raw)


def _number(raw: str) -> int:
    if not (raw.isascii() and raw.isdecimal() and len(raw) < 19):
        raise argparse.ArgumentTypeError("write a number, such as 3")
    return int(raw)


def _sha256(raw: str) -> str:
    if not re.fullmatch("[0-9a-f]{64}", raw):
        raise argparse.ArgumentTypeError("write the 64 characters after 'Last hash:'")
    return raw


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
    command = loan.add_parser(
        "seed", help="add a loan and its filings from a TOML file; safe to repeat"
    )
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

    audit = groups.add_parser("audit", help="who did what, and is the log of it unchanged")
    audits = audit.add_subparsers(required=True, metavar="...")
    command = audits.add_parser("show", help="trace a loan term, or list the calls of a job")
    about = command.add_mutually_exclusive_group(required=True)
    about.add_argument(
        "--term-version",
        type=_number,
        metavar="ID",
        help="a loan term back to its quote, its proposal and its approver",
    )
    about.add_argument("--job", type=UUID, metavar="ID", help="every tool call for this job")
    command.set_defaults(run=audit_show)
    command = audits.add_parser("verify", help="check that no row was changed or taken out")
    command.add_argument(
        "--expect-last-hash",
        type=_sha256,
        metavar="HASH",
        help="the last hash from an earlier check; fails if the log doesn't have it any more",
    )
    command.set_defaults(run=audit_verify)

    usage = groups.add_parser("usage", help="which model did what in a job, and why")
    usages = usage.add_subparsers(required=True, metavar="...")
    command = usages.add_parser(
        "show", help="each step of a job with its model, the reason and what it used"
    )
    command.add_argument("--job", type=UUID, metavar="ID", required=True, help="the job's id")
    command.set_defaults(run=usage_show)

    filings = groups.add_parser("filings", help="loan filings as HTML files").add_subparsers(
        required=True, metavar="..."
    )
    command = filings.add_parser(
        "inspect", help="show what the parser makes of files, and the inline styles it doesn't know"
    )
    command.add_argument(
        "path", type=Path, nargs="+", metavar="PATH", help="an HTML file, or a folder of them"
    )
    command.add_argument("--sections", action="store_true", help="also list the section ids")
    command.set_defaults(run=filings_inspect)

    servers = groups.add_parser("serve", help="run one of the servers").add_subparsers(
        required=True, metavar="..."
    )
    for name, server, port, does in (
        ("filings", serve_filings, 8101, "read, search and compare filings"),
        ("loanbook", serve_loan_book, 8102, "read loan terms, propose changes and decide on them"),
        ("api", serve_api, None, "sign in, and start, follow, resume and cancel jobs"),
    ):
        command = servers.add_parser(name, help=does)
        command.add_argument(
            "--port",
            type=_port,
            default=port,
            help=f"on 127.0.0.1 (default: {port or 'DESK_API_PORT, which is 8000'})",
        )
        command.add_argument(
            "--container-name",
            metavar="NAME",
            help="in a container: listen for the others on its network, which call it by this name",
        )
        command.set_defaults(run=serve, server=server)

    command = groups.add_parser("worker", help="run the jobs that the API starts")
    command.set_defaults(run=worker)

    tiny = groups.add_parser("demo", help="one invented loan, end to end").add_subparsers(
        required=True, metavar="..."
    )
    command = tiny.add_parser(
        "run", help="alice has the agent propose changes, with a scripted model; free"
    )
    command.set_defaults(run=demo_run)
    command = tiny.add_parser("review", help="approve or reject what the agent proposed")
    command.add_argument(
        "--as",
        dest="name",
        type=_name,
        required=True,
        metavar="NAME",
        help="who decides, by user name in Keycloak: somebody who is signed in, such as bob",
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
    # Closing the terminal stops a program just as Ctrl-C does. Without this, Claude Code would go
    # on alone, since it runs in a session of its own. ``nohup`` still works.
    if signal.getsignal(signal.SIGHUP) == signal.SIG_DFL:
        signal.signal(signal.SIGHUP, lambda *_: signal.raise_signal(signal.SIGINT))
    try:
        asyncio.run(command(settings, args))
        return 0
    except demo.ReviewStopped:
        print("Stopped. What you recorded is kept, and the rest still waits.")
        return 0
    except (EOFError, KeyboardInterrupt):
        problem = "stopped before the end. What you recorded is kept, and the rest still waits."
    except Refused as refused:
        problem = f"refused ({refused.code}): {demo.printable(refused)}"
    except (
        AgentStopped,
        AuditProblem,
        KeycloakRefuses,
        KeycloakUnreachable,
        MissingPassword,
        MissingSecret,
        RoleMissing,
        SeedConflict,
        SignInNeeded,
        ToolCallFailed,
        WrongPort,
        UnreadableFiling,
    ) as error:
        problem = demo.printable(error)
    except FileNotFoundError as error:
        problem = f"can't find {error.filename}. Run desk from the top folder of the repo."
    except IsADirectoryError as error:
        problem = f"{error.filename} is a folder, not a file."
    except OSError as error:
        if error.errno != errno.EADDRINUSE:
            raise
        problem = (
            "another program uses that port. Choose one with --port, or for the job API with "
            "DESK_API_PORT in .env."
        )
    except (tomllib.TOMLDecodeError, ValidationError) as error:
        problem = f"a loan file has a mistake in it: {error}"
    except OperationalError as error:
        # No code: the server wasn't reached. 28 is a wrong password, 3D no such database, 57 a
        # server that is starting or stopping. Anything else isn't about signing in.
        if (getattr(error.orig, "sqlstate", None) or "08")[:2] not in {"08", "28", "3D", "57"}:
            raise
        problem = (
            f"can't sign in to Postgres at {settings.db_host}:{settings.db_port}. "
            "Start it and set it up with: docker compose run --build --rm migrate"
        )
    except ProgrammingError as error:
        if getattr(error.orig, "sqlstate", None) not in {"3F000", "42P01", "42703", "42883"}:
            raise
        problem = (
            "tables are missing or from an earlier version. "
            "Run: docker compose run --build --rm migrate"
        )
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
