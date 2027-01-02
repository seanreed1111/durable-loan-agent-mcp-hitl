"""The file of the kill benchmark, which has to survive a stop, and the results from it."""

import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from benchmarks.fictional_loan import read_loan_script
from benchmarks.kill_points import RandomKills, Where
from benchmarks.one_job import Arm, JobResult, Kill
from benchmarks.prediction import predict
from benchmarks.report import NotFinished, as_markdown, wanted, work_out, write
from benchmarks.results_file import Conditions, FaultRow, ResultsFile, Row, WrongFile

CONDITIONS = Conditions(
    is_trial=False,
    commit="c" * 40,
    protocol_sha256="a" * 64,
    data_commit="d" * 40,
    clean_run=112,
    budget=224,
    expected_kills=(0.5, 1, 2, 4),
    seeds=(20_001, 20_100),  # not the ones that count
    stalled_after_seconds=4,
    versions={"Python": "3.13.1"},
    computer={"Processors": "4"},
)
SCRIPT = read_loan_script()
WITHOUT = {0.5: 93, 1: 75, 2: 42, 4: 5}  # what the kills of those seeds come to
NOON = dt.datetime(2027, 1, 2, 17, 0, tzinfo=dt.UTC)


def _result(**changes: Any) -> JobResult:
    fields: dict[str, Any] = {
        "reached_approval": True,
        "is_right": True,
        "has_no_duplicates": True,
        "audit_log_is_intact": True,
        "requests": 112,
        "budget": 224,
        "ran_out_of_budget": False,
        "kills": (),
        "summaries": 0,
        "state": "waiting_for_person",
        "problems": (),
        "seconds": 30.0,
    }
    return JobResult.model_validate(fields | changes)


def _row(arm: Arm, rate: float, seed: int, **changes: Any) -> Row:
    return Row(
        arm=arm,
        expected_kills=rate,
        seed=seed,
        ended_at=NOON + dt.timedelta(minutes=seed % 1000),
        at_once=2,
        result=_result(**changes),
    )


def _as_predicted(arm: Arm, rate: float, seed: int) -> dict[str, Any]:
    plan = RandomKills(rate, seed, clean_run=112, budget=224)
    expected = predict(SCRIPT, plan, 224, skips_checkpoints=arm == "without_checkpoints")
    kills = tuple(
        Kill(request=request, where=where, tool=tool, seconds_until_next_request=5.5)
        for request, where, tool in expected.kills
    )
    ended = expected.is_completed
    return {
        "requests": expected.requests,
        "kills": kills,
        "reached_approval": ended,
        "is_right": ended,
        "ran_out_of_budget": not ended,
    }


ODD_ONE = ("with_checkpoints", 4, 20_007)


def _full(path: Path, **wrong: Any) -> ResultsFile:
    """Every job of the 800, as its kills say. With ``wrong``, one job ends like that."""
    file = ResultsFile(path)
    file.begin(CONDITIONS)
    for arm, rate, seed in sorted(wanted(CONDITIONS)):
        changes = _as_predicted(arm, rate, seed)
        if (arm, rate, seed) == ODD_ONE:
            changes |= wrong
        file.rows.append(_row(arm, rate, seed, **changes))
    return file


@pytest.mark.parametrize(
    "check", ["reached_approval", "is_right", "has_no_duplicates", "audit_log_is_intact"]
)
def test_a_job_is_only_finished_if_all_four_are_true(check: str) -> None:
    assert _result().is_completed
    assert not _result(**{check: False}).is_completed


def test_the_benchmark_goes_on_where_it_was(tmp_path: Path) -> None:
    path = tmp_path / "jobs.jsonl"
    file = ResultsFile(path)
    file.begin(CONDITIONS)
    kill = Kill(request=3, where=Where.AFTER_THE_WRITE, tool="x", seconds_until_next_request=5.5)
    file.add(_row("with_checkpoints", 1, 1, kills=(kill,)))
    file.add(
        FaultRow(arm="with_checkpoints", expected_kills=1, seed=2, ended_at=NOON, fault="It broke.")
    )
    again = ResultsFile(path)
    again.begin(CONDITIONS)
    assert (again.rows, again.faults) == (file.rows, file.faults)
    assert len(path.read_text().splitlines()) == 3


def test_half_a_line_is_dropped_and_its_job_is_run_again(tmp_path: Path) -> None:
    path = tmp_path / "jobs.jsonl"
    file = ResultsFile(path)
    file.begin(CONDITIONS)
    file.add(_row("with_checkpoints", 1, 1))
    file.add(_row("with_checkpoints", 1, 2))
    path.write_bytes(path.read_bytes()[:-40])
    again = ResultsFile(path)
    assert [row.seed for row in again.rows] == [1]
    again.add(_row("with_checkpoints", 1, 2))
    assert [row.seed for row in ResultsFile(path).rows] == [1, 2]


@pytest.mark.parametrize("name", sorted(CONDITIONS.model_dump().keys() - {"computer"}))
def test_jobs_under_other_conditions_cant_be_added(tmp_path: Path, name: str) -> None:
    path = tmp_path / "jobs.jsonl"
    ResultsFile(path).begin(CONDITIONS)
    now = CONDITIONS.model_dump()[name]
    other = {
        bool: lambda: not now,
        int: lambda: now + 1,
        str: lambda: f"{now}x",
        tuple: lambda: tuple(part + 1 for part in now),
        dict: lambda: {"Python": "3.13.2"},
    }[type(now)]()
    changed = CONDITIONS.model_copy(update={name: other})
    with pytest.raises(WrongFile, match=name):
        ResultsFile(path).begin(changed)


def test_another_computer_may_go_on(tmp_path: Path) -> None:
    path = tmp_path / "jobs.jsonl"
    ResultsFile(path).begin(CONDITIONS)
    ResultsFile(path).begin(CONDITIONS.model_copy(update={"computer": {"Processors": "8"}}))


def test_a_job_cant_have_two_results(tmp_path: Path) -> None:
    path = tmp_path / "jobs.jsonl"
    file = ResultsFile(path)
    file.begin(CONDITIONS)
    for _ in range(2):
        file.add(_row("with_checkpoints", 1, 1))
    with pytest.raises(WrongFile, match="two results"):
        ResultsFile(path)


def test_there_are_no_results_before_the_last_job(tmp_path: Path) -> None:
    file = _full(tmp_path / "jobs.jsonl")
    assert len(file.rows) == 800
    file.rows.pop()
    with pytest.raises(NotFinished, match="1 of 800 jobs"):
        work_out(file, SCRIPT)
    with pytest.raises(NotFinished, match="nothing"):
        work_out(ResultsFile(tmp_path / "other.jsonl"), SCRIPT)


def test_the_results_have_everything_that_the_protocol_promises(tmp_path: Path) -> None:
    file = _full(tmp_path / "jobs.jsonl")
    fault = FaultRow(
        arm="with_checkpoints", expected_kills=1, seed=2, ended_at=NOON, fault="It broke."
    )
    file.faults = [fault, fault]
    results = work_out(file, SCRIPT)
    assert [(g.expected_kills, g.arm, g.completed) for g in results.groups] == [
        (rate, arm, count)
        for rate in (0.5, 1, 2, 4)
        for arm, count in (("with_checkpoints", 100), ("without_checkpoints", WITHOUT[rate]))
    ]
    assert results.fits_the_formula
    text = as_markdown(results)
    assert "| 2 | Without checkpoints | 42 of 100 | 32.8% to 51.8% | 39.9% |" in text
    assert "no job. Every one that didn't finish had run out of its budget" in text
    assert "2 times: With checkpoints, 1 kills expected: It broke." in text
    assert "every job took exactly the requests" in text
    assert "2027-01-02 12:01 PM EST to 2027-01-02 1:40 PM EST" in text
    for what in ("c" * 40, "d" * 40, "a" * 64, "20001 to 20100", "3.13.1"):
        assert what in text
    assert "wrong with this benchmark" not in text
    for path in write(results, tmp_path):
        assert path.read_text()


def test_a_wrong_result_shows_and_isnt_hidden_among_those_out_of_budget(tmp_path: Path) -> None:
    results = work_out(_full(tmp_path / "jobs.jsonl", is_right=False), SCRIPT)
    assert [g.ended_wrong for g in results.groups].count(1) == 1
    assert "1 with checkpoints, 0 without checkpoints" in as_markdown(results)
    (surprise,) = results.surprises
    assert (surprise.arm, surprise.expected_kills, surprise.seed) == ODD_ONE
    assert surprise.what == "it should have finished"
    assert "1 went otherwise. They count as they ended." in as_markdown(results)
    (worst,) = [g for g in results.groups if (g.arm, g.expected_kills) == ("with_checkpoints", 4)]
    assert worst.completed == 99


def test_counts_that_dont_fit_the_formula_are_said_to_be_wrong_at_the_top(tmp_path: Path) -> None:
    file = _full(tmp_path / "jobs.jsonl")
    file.rows = [
        row.model_copy(update={"result": _result()}) if row.expected_kills == 4 else row
        for row in file.rows
    ]
    results = work_out(file, SCRIPT)
    assert not results.fits_the_formula
    assert "**Something is wrong with this benchmark:**" in as_markdown(results)[:200]


def test_a_job_that_took_another_way_is_listed(tmp_path: Path) -> None:
    """Such as one whose agent crashed by itself. It counts, but nobody may overlook it."""
    results = work_out(_full(tmp_path / "jobs.jsonl", requests=150, kills=()), SCRIPT)
    (surprise,) = results.surprises
    assert surprise.what.startswith("150 requests and not ")
    assert "kills at [] and not [" in surprise.what


def test_a_line_that_cant_be_read_is_named_as_that(tmp_path: Path) -> None:
    path = tmp_path / "jobs.jsonl"
    file = ResultsFile(path)
    file.begin(CONDITIONS)
    odd = "a problem\u2028with a line break of its own, \u201cquoted\u201d"
    file.add(_row("with_checkpoints", 1, 1, problems=(odd,)))
    file.add(_row("with_checkpoints", 1, 2, problems=(odd,)))
    path.write_bytes(path.read_bytes().rpartition(b"\x80")[0])  # in the middle of a character
    (row,) = ResultsFile(path).rows
    assert row.result.problems == (odd,)
    path.write_bytes(path.read_bytes() + b"not a job\n")
    with pytest.raises(WrongFile, match="can't be read"):
        ResultsFile(path)
