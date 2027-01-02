"""The check of model routing: does a job end with the same proposals with it and without it?

    uv run python -m benchmarks.kill_benchmark fetch-loan   # once, for the thirteen filings
    uv run python -m benchmarks.routing_check

It runs one job with ``DESK_USES_MODEL_ROUTING`` off and one with it on, over the invented loan with
two long copies of the agreement added (``long_copies.py``). The queue, the worker, Claude Code,
both MCP servers and Postgres are real, in a database of the check's own. Both models are a script,
so it is free, and it can't say how well a model reads or what routing would save.
"""

import asyncio
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from docker.errors import DockerException

from benchmarks.databases import Databases, open_databases
from benchmarks.fictional_loan import Answer, LoanNotFetched, duplicates, what_is_wrong
from benchmarks.long_copies import (
    LOAN_ID,
    answers_with_long_copies,
    read_loan_with_long_copies,
    script_with_long_copies,
)
from loan_desk.agent.options import ModelConnection
from loan_desk.agent.scripted import Script, ScriptedModel
from loan_desk.agent.scripted_api import ScriptedApi
from loan_desk.cli import run_worker
from loan_desk.db import open_engine
from loan_desk.filings.load import load_filings, read_filings
from loan_desk.jobs.control import start_job
from loan_desk.jobs.queue import ProcrastinateQueue
from loan_desk.jobs.states import Job, find_job
from loan_desk.jobs.usage_show import JobUsage, show_usage, usage_of
from loan_desk.loan_file import LoanFile
from loan_desk.loanbook.models import ChangeSet
from loan_desk.loanbook.seed import seed_loan
from loan_desk.mcp_servers.serving import open_loan_book, serve_filings, serve_loan_book
from tests.support.sign_ins import let_agent_work_for

_STOP_AFTER_SECONDS = 10 * 60


@dataclass(frozen=True)
class Checked:
    """How one job ended."""

    job: Job
    change_sets: Sequence[ChangeSet]
    problems: Sequence[str]  # against the answers
    usage: JobUsage
    requests: Mapping[str, int]  # by model


async def run_one(
    databases: Databases,
    loan: LoanFile,
    script: Script,
    answers: Mapping[str, Answer],
    folder: Path,
    *,
    uses_model_routing: bool,
    overlooks: Sequence[str] = (),
) -> Checked:
    async with databases.new() as fresh:
        settings = fresh.model_copy(
            update={"uses_model_routing": uses_model_routing, "agent_folder": folder / "agent"}
        )
        async with open_engine(settings, "desk_owner") as owner:
            await seed_loan(owner, loan)
            await load_filings(owner, LOAN_ID, read_filings(loan))
        alice = await let_agent_work_for(settings, "alice")
        with ScriptedApi(ScriptedModel(script, overlooks=overlooks)) as api:
            async with (
                serve_filings(settings) as filings,
                serve_loan_book(settings) as loan_book,
                open_engine(settings, "desk_api") as engine,
            ):
                here = settings.model_copy(
                    update={"filings_url": filings, "loanbook_url": loan_book}
                )
                model = ModelConnection(
                    base_url=api.url, api_key="sk-ant-FAKEFAKEFAKE-scripted-model"
                )
                worker = asyncio.create_task(run_worker(here, model))
                try:
                    job = await start_job(engine, ProcrastinateQueue(), alice, LOAN_ID, uuid4().hex)
                    async with asyncio.timeout(_STOP_AFTER_SECONDS):
                        while job.state in ("queued", "running") and not worker.done():
                            await asyncio.sleep(0.2)
                            async with engine.connect() as conn:
                                job = await find_job(conn, job.job_id)
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
            asked = [str(request["model"]) for request in api.requests]
        async with open_loan_book(settings) as book:
            change_sets = await book.get_change_sets(LOAN_ID)
        problems = [*([job.problem] if job.problem else ())]
        if (job.state, job.waiting_for) != ("waiting_for_person", ("approval",)):
            problems.append(f"The job is {job.state}.")
        problems += [*what_is_wrong(change_sets, answers), *duplicates(change_sets)]
        return Checked(
            job,
            change_sets,
            problems,
            await usage_of(settings, job.job_id),
            {model: asked.count(model) for model in sorted(set(asked))},
        )


def differences(one: Sequence[ChangeSet], other: Sequence[ChangeSet]) -> Sequence[str]:
    """Filings for which two jobs propose something else. Ids and times always differ."""
    first, second = _proposed(one), _proposed(other)
    return sorted(name for name in {*first, *second} if first.get(name) != second.get(name))


def _proposed(change_sets: Sequence[ChangeSet]) -> Mapping[str, object]:
    return {
        change_set.document_id: (
            change_set.status,
            [
                line.model_dump(exclude={"change_id", "base_change_id", "base_term_version_id"})
                for line in change_set.lines
            ],
            [facility.model_dump() for facility in change_set.facilities],
        )
        for change_set in change_sets
        if change_set.status != "withdrawn"
    }


async def check() -> bool:
    with TemporaryDirectory(prefix="routing-check-") as temporary:
        folder = Path(temporary)
        loan = read_loan_with_long_copies(folder)
        script, answers = script_with_long_copies(), answers_with_long_copies()
        print("Starting Postgres, and then two jobs side by side.", flush=True)
        async with open_databases() as databases:
            off, on = await asyncio.gather(
                *(
                    run_one(
                        databases, loan, script, answers, folder / name, uses_model_routing=is_on
                    )
                    for name, is_on in (("off", False), ("on", True))
                )
            )
    print("\nWith model routing, `desk usage show` says:\n")
    show_usage(on.usage, print)
    print()
    for name, checked in (("off", off), ("on", on)):
        requests = ", ".join(f"{count} to {model}" for model, count in checked.requests.items())
        print(f"Routing {name}: {len(checked.change_sets)} filings done. Requests: {requests}.")
        for problem in checked.problems:
            print(f"  WRONG: {problem}")
    if different := differences(off.change_sets, on.change_sets):
        print(f"WRONG: the two jobs propose different things for {', '.join(different)}.")
    is_right = not (off.problems or on.problems or different)
    if is_right:
        print("Both jobs end with the same proposals, and they are the right ones.")
    return is_right


def main() -> int:
    try:
        return 0 if asyncio.run(check()) else 1
    except KeyboardInterrupt:
        return 130
    except (LoanNotFetched, DockerException) as error:
        print(f"routing check: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
