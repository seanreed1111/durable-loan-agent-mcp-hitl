"""The kill benchmark: how many jobs end right when their workers are killed at random.

    uv run python -m benchmarks.kill_benchmark fetch-loan   # once
    uv run python -m benchmarks.kill_benchmark run --trial 1   # eight jobs, to see that it works
    uv run python -m benchmarks.kill_benchmark run   # the 800 jobs. Ctrl-C stops, run goes on
    uv run python -m benchmarks.kill_benchmark report   # once more from the file, without running

It is free: the model is a script. kill-benchmark-protocol.md says what is measured and why.
"""

import argparse
import asyncio
import fcntl
import hashlib
import os
import platform
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir

from claude_agent_sdk._cli_version import __cli_version__
from docker.errors import DockerException

from benchmarks import protocol
from benchmarks.databases import IMAGE, Databases, open_databases
from benchmarks.fictional_loan import (
    DATA_COMMIT,
    ROOT,
    Answer,
    LoanNotFetched,
    fetch_loan,
    read_answers,
    read_loan,
    read_loan_script,
)
from benchmarks.kill_points import KillPlan, NoKills, RandomKills
from benchmarks.one_job import (
    STALLED_AFTER_SECONDS,
    Arm,
    BenchmarkFault,
    JobResult,
    Trial,
    run_job,
)
from benchmarks.report import NAMES, NotFinished, as_markdown, surprise_in, wanted, work_out, write
from benchmarks.results_file import Conditions, FaultRow, ResultsFile, Row, WrongFile
from loan_desk.agent.scripted import Script
from loan_desk.clock import SystemClock

FOLDER = Path(__file__).parent
RESULTS, TRIALS = FOLDER / "results", FOLDER / "trial-results"
JOBS_FILE = "kill-benchmark-jobs.jsonl"
KEPT_LOGS = FOLDER / "kept-logs"  # of jobs that ended wrong, or of which the benchmark lost hold
MOST_FAULTS_IN_A_ROW = 3
MOST_AT_ONCE = 16  # more would run out of connections to Postgres


class NotReady(Exception):
    """Something has to be put right first. The message says what."""


class Runner:
    """Runs the jobs that a file doesn't have yet, some of them side by side."""

    def __init__(
        self, databases: Databases, file: ResultsFile, at_once: int, work_folder: Path
    ) -> None:
        self._databases = databases
        self._file = file
        self._at_once = at_once
        self._work_folder = work_folder
        self._script: Script = read_loan_script()
        self._answers: Mapping[str, Answer] = read_answers(read_loan())
        self._faults_in_a_row = 0
        self._began = time.monotonic()
        self._new = 0

    async def check_clean_runs(self) -> None:
        """Without a kill, both arms finish with the same number of requests. The rest hangs on
        that."""
        results = await asyncio.gather(
            *(self._until_it_has_a_result(NoKills(), arm, "a job without a kill") for arm in NAMES)
        )
        for arm, result in zip(NAMES, results, strict=True):
            if not result.is_completed or result.requests != protocol.CLEAN_RUN:
                raise NotReady(
                    f"{NAMES[arm]}, a job without a kill took {result.requests} requests and not "
                    f"{protocol.CLEAN_RUN}, or ended wrong: {result.problems}. Nothing was counted."
                )

    async def run_all(self) -> None:
        conditions = self._file.conditions
        assert conditions is not None
        done = {row.key for row in self._file.rows}
        # Seed by seed, so that a busy hour of the computer hits all rates and both arms alike.
        left = sorted(wanted(conditions) - done, key=lambda key: (key[2], key[1], key[0]))
        self._total, self._began = len(wanted(conditions)), time.monotonic()
        queue = iter(left)

        async def take() -> None:
            for arm, rate, seed in queue:
                await self._run_and_keep(arm, rate, seed)

        tasks = [asyncio.create_task(take()) for _ in range(self._at_once)]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_and_keep(self, arm: Arm, rate: float, seed: int) -> None:
        plan = RandomKills(rate, seed, clean_run=protocol.CLEAN_RUN, budget=protocol.BUDGET)

        def keep(fault: BenchmarkFault) -> None:
            self._file.add(
                FaultRow(
                    arm=arm,
                    expected_kills=rate,
                    seed=seed,
                    ended_at=SystemClock().now(),
                    fault=str(fault),
                )
            )

        name = f"{rate:g} kills expected, seed {seed}"
        result = await self._until_it_has_a_result(plan, arm, name, keep)
        row = Row(
            arm=arm,
            expected_kills=rate,
            seed=seed,
            ended_at=SystemClock().now(),
            at_once=self._at_once,
            result=result,
        )
        assert self._file.conditions is not None
        check_nothing_changed(self._file.conditions)
        self._file.add(row)
        self._new += 1
        print(self._line(row), flush=True)

    async def _until_it_has_a_result(
        self,
        plan: KillPlan,
        arm: Arm,
        name: str,
        keep: Callable[[BenchmarkFault], None] = lambda _: None,
    ) -> JobResult:
        while True:
            try:
                result = await self._run(plan, arm, name.replace(" ", "-"), protocol.BUDGET)
            except BenchmarkFault as fault:
                keep(fault)
                print(f"Runs again: {NAMES[arm]}, {name}. {fault}", flush=True)
                self._faults_in_a_row += 1
                if self._faults_in_a_row >= MOST_FAULTS_IN_A_ROW:
                    raise NotReady(
                        f"The benchmark failed {MOST_FAULTS_IN_A_ROW} times in a row, so it stops. "
                        f"The logs are in {KEPT_LOGS}. Is Docker running, and the computer not too "
                        "busy? A smaller --at-once may help."
                    ) from fault
                continue
            self._faults_in_a_row = 0
            return result

    def _line(self, row: Row) -> str:
        result, done = row.result, len(self._file.rows)
        end = (
            "finished"
            if result.is_completed
            else "out of budget"
            if result.ran_out_of_budget
            else f"ENDED WRONG: {'; '.join(result.problems)}"
        )
        if surprise := surprise_in(row, self._script):
            end += f". NOT AS ITS KILLS SAY: {surprise}"
        left = (time.monotonic() - self._began) / self._new * (self._total - done) / 60
        return (
            f"[{done}/{self._total}] {NAMES[row.arm]}, {row.expected_kills:g} kills expected, "
            f"seed {row.seed}: {end} ({result.requests} requests, {len(result.kills)} kills, "
            f"{result.seconds:.0f} s). About {left:.0f} minutes left."
        )

    async def _run(self, plan: KillPlan, arm: Arm, name: str, budget: int) -> JobResult:
        trial = Trial(plan, budget, skips_checkpoints=arm == "without_checkpoints")
        with TemporaryDirectory(dir=self._work_folder, ignore_cleanup_errors=True) as temporary:
            folder, keeps_log = Path(temporary), True
            try:
                async with self._databases.new() as settings:
                    result = await run_job(settings, self._script, self._answers, trial, folder)
                keeps_log = not (result.is_completed or result.ran_out_of_budget)
                return result
            except (BenchmarkFault, asyncio.CancelledError):
                raise
            except Exception as error:  # Postgres or Docker, most of all
                raise BenchmarkFault(f"{type(error).__name__}: {error}") from error
            finally:
                log = folder / "workers.log"
                if keeps_log and log.exists():
                    KEPT_LOGS.mkdir(exist_ok=True)
                    shutil.copyfile(log, KEPT_LOGS / f"{arm}-{name}-{time.time_ns()}.log")


def _git(*arguments: str) -> str:
    done = subprocess.run(["git", *arguments], cwd=ROOT, check=True, capture_output=True, text=True)
    return done.stdout


def _commit(*, is_trial: bool) -> str:
    """The commit that the jobs run on. For a counted run, nothing may differ from it."""
    commit = _git("rev-parse", "HEAD").strip()
    status = _git("status", "--porcelain", "--untracked-files=all", "--no-renames", "-z")
    paths = [line[3:] for line in status.split("\0") if line]
    changed = [path for path in paths if not path.startswith("benchmarks/results/")]
    if changed and not is_trial:
        raise NotReady(
            "These files aren't as they are in the commit, so nobody could run the same again: "
            f"{', '.join(changed[:5])}. Commit them or put them back first."
        )
    return f"{commit} with changes" if changed else commit


def check_nothing_changed(conditions: Conditions) -> None:
    """Every new worker reads the code again. So a pull or an edit during a run would change what is
    measured, and the file would still name the old commit."""
    now = _commit(is_trial=conditions.is_trial)
    if now != conditions.commit:
        raise NotReady(
            f"This clone is no longer as it was at the start ({conditions.commit}), so the job "
            "that was just over isn't kept. Go back to that commit, and start again to go on."
        )


def _conditions(trial: int | None) -> Conditions:
    seeds = protocol.SEEDS if trial is None else protocol.TRIAL_SEEDS[:trial]
    return Conditions(
        is_trial=trial is not None,
        commit=_commit(is_trial=trial is not None),
        protocol_sha256=protocol.protocol_sha256(),
        data_commit=DATA_COMMIT,
        clean_run=protocol.CLEAN_RUN,
        budget=protocol.BUDGET,
        expected_kills=protocol.EXPECTED_KILLS,
        seeds=(seeds[0], seeds[-1]),
        stalled_after_seconds=STALLED_AFTER_SECONDS,
        versions={
            "Python": platform.python_version(),
            "Postgres": IMAGE.partition(":")[2],
            "Claude Agent SDK": version("claude-agent-sdk"),
            "Claude Code": __cli_version__,
            "MCP SDK": version("mcp"),
            "procrastinate": version("procrastinate"),
        },
        computer={
            "System": f"{platform.system()} {platform.release()}",
            "Processors": str(os.cpu_count()),
        },
    )


@contextmanager
def _only_one(folder: Path) -> Generator[None]:
    """Two of these would write to the same file."""
    folder.mkdir(parents=True, exist_ok=True)
    handle = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    except BlockingIOError:
        raise NotReady("The benchmark is running already, in another terminal.") from None
    finally:
        os.close(handle)


@contextmanager
def _work_folder(results: Path) -> Generator[Path]:
    """For what the jobs leave behind. It has the same name each time, so the next run clears up
    after one that was killed. Whoever calls this is the only one."""
    name = hashlib.sha256(str(results.resolve()).encode()).hexdigest()[:12]
    folder = Path(gettempdir()) / f"kill-benchmark-{name}"
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(mode=0o700)
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


async def run(trial: int | None, at_once: int) -> None:
    read_loan()  # so that a missing one shows before anything starts
    folder = RESULTS if trial is None else TRIALS
    with _only_one(folder):
        if trial is not None:
            (folder / JOBS_FILE).unlink(missing_ok=True)  # each trial is one of its own
        file = ResultsFile(folder / JOBS_FILE)
        file.begin(_conditions(trial))
        total = len(wanted(file.conditions)) if file.conditions else 0
        if len(file.rows) < total:
            print(f"{len(file.rows)} of {total} jobs are done. Starting Postgres.", flush=True)
            with _work_folder(folder) as work_folder:
                async with open_databases() as databases:
                    runner = Runner(databases, file, at_once, work_folder)
                    print("First a job without a kill in each arm, as a check.", flush=True)
                    await runner.check_clean_runs()
                    await runner.run_all()
        _report(file, folder)


def _report(file: ResultsFile, folder: Path) -> None:
    results = work_out(file, read_loan_script())
    paths = write(results, folder)
    print("\n" + as_markdown(results))
    print("Written to:", *(path.relative_to(ROOT) for path in (file.path, *paths)), sep="\n  ")


def _up_to(most: int) -> Callable[[str], int]:
    def read(raw: str) -> int:
        if not raw.isdecimal() or not 1 <= int(raw) <= most:
            raise argparse.ArgumentTypeError(f"write a number from 1 to {most}")
        return int(raw)

    return read


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m benchmarks.kill_benchmark",
        description="How many jobs end right when their workers are killed at random. Free.",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    commands.add_parser("fetch-loan", help="get the invented loan, at the commit it is pinned to")
    command = commands.add_parser("run", help="run the jobs that are left. Ctrl-C stops it")
    command.add_argument(
        "--trial",
        type=_up_to(len(protocol.TRIAL_SEEDS)),
        metavar="N",
        help="only N seeds for each rate and arm, with seeds that never count",
    )
    command.add_argument(
        "--at-once",
        type=_up_to(MOST_AT_ONCE),
        default=2,
        metavar="N",
        help=f"jobs side by side, up to {MOST_AT_ONCE} (default: 2)",
    )
    command = commands.add_parser("report", help="work out the results again from the jobs' file")
    command.add_argument("--trial", action="store_true", help="of the last trial")
    return parser


def _stop_on_signals() -> None:
    """A closed terminal and `kill` stop it just as Ctrl-C does."""
    signal.signal(signal.SIGINT, signal.default_int_handler)  # a shell ignores it behind an `&`
    signal.signal(signal.SIGTERM, lambda *_: signal.raise_signal(signal.SIGINT))
    if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:  # as nohup has it
        signal.signal(signal.SIGHUP, lambda *_: signal.raise_signal(signal.SIGINT))


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _stop_on_signals()
    try:
        if args.command == "fetch-loan":
            fetch_loan()
        elif args.command == "report":
            folder = TRIALS if args.trial else RESULTS
            _report(ResultsFile(folder / JOBS_FILE), folder)
        else:
            asyncio.run(run(args.trial, args.at_once))
        return 0
    except KeyboardInterrupt:
        print("\nStopped. The jobs that were over are kept. Start it again to go on.")
        return 130
    except (
        LoanNotFetched,
        NotFinished,
        NotReady,
        WrongFile,
        DockerException,
        subprocess.CalledProcessError,
    ) as error:
        print(f"kill benchmark: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
