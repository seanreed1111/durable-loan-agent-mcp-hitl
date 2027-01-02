"""What the command does around the jobs: the clone that they run from, faults, signals, folders."""

import asyncio
import signal
import subprocess
from collections.abc import Generator
from pathlib import Path

import pytest

from benchmarks import kill_benchmark
from benchmarks.kill_benchmark import NotReady, Runner, check_nothing_changed
from benchmarks.kill_points import KillPlan
from benchmarks.one_job import Arm, BenchmarkFault, JobResult
from benchmarks.results_file import ResultsFile
from tests.unit.test_kill_benchmark_results import CONDITIONS, _result


def _git(folder: Path, *arguments: str) -> None:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.com"]
    subprocess.run(["git", *identity, *arguments], cwd=folder, check=True, capture_output=True)


@pytest.fixture
def clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _git(tmp_path, "init", "--quiet")
    (tmp_path / "AGENTS.md").write_text("one")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "--quiet", "-m", "one")
    monkeypatch.setattr(kill_benchmark, "ROOT", tmp_path)
    return tmp_path


def test_a_counted_run_needs_a_clone_without_changes(clone: Path) -> None:
    commit = kill_benchmark._commit(is_trial=False)
    results = clone / "benchmarks" / "results"
    results.mkdir(parents=True)
    (results / "kill-benchmark-jobs.jsonl").write_text("{}\n")
    assert kill_benchmark._commit(is_trial=False) == commit  # its own results don't count
    _git(clone, "add", "benchmarks")
    assert kill_benchmark._commit(is_trial=False) == commit
    (clone / "AGENTS.md").write_text("two")
    with pytest.raises(NotReady, match=r": AGENTS\.md\. Commit them"):
        kill_benchmark._commit(is_trial=False)
    assert kill_benchmark._commit(is_trial=True) == f"{commit} with changes"


@pytest.mark.parametrize("is_committed", [False, True])
def test_a_clone_that_changes_during_a_run_stops_it(clone: Path, is_committed: bool) -> None:
    now = {"commit": kill_benchmark._commit(is_trial=False)}
    conditions = CONDITIONS.model_copy(update=now)
    check_nothing_changed(conditions)
    (clone / "AGENTS.md").write_text("two")
    if is_committed:
        _git(clone, "commit", "--quiet", "--all", "-m", "two")
    with pytest.raises(NotReady):
        check_nothing_changed(conditions)


class _Faulty(Runner):
    """Its jobs go wrong a few times before they have a result."""

    def __init__(self, folder: Path, faults: int) -> None:
        file = ResultsFile(folder / "jobs.jsonl")
        file.begin(CONDITIONS)
        self._file = file
        self._faults_in_a_row = 0
        self._left = faults

    async def _run(self, plan: KillPlan, arm: Arm, name: str, budget: int) -> JobResult:
        if self._left:
            self._left -= 1
            raise BenchmarkFault("It was busy.")
        return _result()


def test_a_busy_moment_at_the_start_isnt_the_end(tmp_path: Path) -> None:
    asyncio.run(_Faulty(tmp_path, 2).check_clean_runs())
    with pytest.raises(NotReady, match="failed 3 times in a row"):
        asyncio.run(_Faulty(tmp_path / "again", 9).check_clean_runs())


def test_the_next_run_clears_up_after_one_that_was_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kill_benchmark, "gettempdir", lambda: str(tmp_path))
    with kill_benchmark._work_folder(tmp_path / "results") as folder:
        left = folder / "a-job"
        left.mkdir()
        with kill_benchmark._work_folder(tmp_path / "results") as again:  # the first one is dead
            assert again == folder
            assert not left.exists()
    assert not folder.exists()


@pytest.fixture
def own_signals() -> Generator[None]:
    names = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    before = [signal.getsignal(name) for name in names]
    yield
    for name, handler in zip(names, before, strict=True):
        signal.signal(name, handler)


@pytest.mark.usefixtures("own_signals")
def test_every_way_to_stop_it_works_also_in_the_background() -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # as a script's `&` leaves it
    signal.signal(signal.SIGHUP, signal.SIG_DFL)
    kill_benchmark._stop_on_signals()
    for name in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        with pytest.raises(KeyboardInterrupt):
            signal.raise_signal(name)


@pytest.mark.usefixtures("own_signals")
def test_nohup_keeps_it_running_when_the_terminal_closes() -> None:
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    kill_benchmark._stop_on_signals()
    signal.raise_signal(signal.SIGHUP)


@pytest.mark.parametrize("arguments", [["--at-once", "17"], ["--trial", "0"], ["--at-once", "x"]])
def test_more_jobs_at_once_than_postgres_takes_are_refused(arguments: list[str]) -> None:
    with pytest.raises(SystemExit):
        kill_benchmark.build_parser().parse_args(["run", *arguments])
