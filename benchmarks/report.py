"""Turns the jobs of a finished benchmark into results: a file for programs and one for people."""

import json
import statistics
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict

from benchmarks.figures import expected_without_checkpoints, fit_p_value, wilson
from benchmarks.kill_points import RandomKills
from benchmarks.one_job import ARMS, Arm
from benchmarks.prediction import predict
from benchmarks.protocol import CONFIDENCE_OF_INTERVALS, FIT_IS_REJECTED_BELOW
from benchmarks.results_file import Conditions, ResultsFile, Row
from loan_desk.agent.scripted import Script
from loan_desk.clock import show_time

NAMES: dict[Arm, str] = {
    "with_checkpoints": "With checkpoints",
    "without_checkpoints": "Without checkpoints",
}


class NotFinished(Exception):
    """Some jobs haven't run yet."""


class Group(BaseModel):
    """The jobs of one arm at one kill rate."""

    model_config = ConfigDict(frozen=True)

    arm: Arm
    expected_kills: float
    jobs: int
    completed: int
    low: float
    high: float
    expected_rate: float | None  # by the formula, for the arm without checkpoints
    ran_out_of_budget: int
    ended_wrong: int  # not for want of budget
    kills: int
    extra_requests_mean: float | None  # of the completed jobs, more than a clean run
    seconds_to_go_on_median: float | None
    seconds_to_go_on_p90: float | None


class Surprise(BaseModel):
    """A job that went otherwise than its kills alone say."""

    model_config = ConfigDict(frozen=True)

    arm: Arm
    expected_kills: float
    seed: int
    what: str


class Results(BaseModel):
    model_config = ConfigDict(frozen=True)

    conditions: Conditions
    first_job_ended_at: AwareDatetime
    last_job_ended_at: AwareDatetime
    jobs: int
    confidence: float
    groups: tuple[Group, ...]
    fit_p_value: float
    fits_the_formula: bool
    surprises: tuple[Surprise, ...]
    faults: dict[str, int]  # jobs that were run again, by arm, rate and reason
    most_jobs_at_once: int


def wanted(conditions: Conditions) -> set[tuple[Arm, float, int]]:
    first, last = conditions.seeds
    return {
        (arm, rate, seed)
        for arm in ARMS
        for rate in conditions.expected_kills
        for seed in range(first, last + 1)
    }


def surprise_in(row: Row, script: Script) -> str | None:
    """How a job differs from what its kills and the script alone say, or None if it doesn't."""
    result = row.result
    plan = RandomKills(
        row.expected_kills, row.seed, clean_run=result.budget // 2, budget=result.budget
    )
    skips = row.arm == "without_checkpoints"
    expected = predict(script, plan, result.budget, skips_checkpoints=skips)
    kills = tuple((kill.request, kill.where, kill.tool) for kill in result.kills)
    found = []
    if result.is_completed != expected.is_completed:
        found.append("it should " + ("" if expected.is_completed else "not ") + "have finished")
    if result.requests != expected.requests:
        found.append(f"{result.requests} requests and not {expected.requests}")
    if kills != expected.kills:
        found.append(
            f"kills at {[k[0] for k in kills]} and not {[k[0] for k in expected.kills]}, "
            "or in other places"
        )
    if result.summaries:
        found.append(f"its conversation was shortened {result.summaries} times")
    if not found:
        return None
    return "; ".join([*found, *result.problems])


def work_out(file: ResultsFile, script: Script) -> Results:
    """``script`` is the agent's. Raises NotFinished as long as a job is missing, so that nobody
    reads half a result."""
    conditions = file.conditions
    if conditions is None:
        raise NotFinished(f"There is nothing in {file.path} yet.")
    jobs = wanted(conditions)
    if missing := len(jobs - {row.key for row in file.rows}):
        raise NotFinished(f"{missing} of {len(jobs)} jobs haven't run yet. Start `run` again.")
    groups = [
        _group(arm, rate, [r for r in file.rows if (r.arm, r.expected_kills) == (arm, rate)])
        for rate in conditions.expected_kills
        for arm in ARMS
    ]
    p_value = fit_p_value(
        [(g.completed, g.jobs, g.expected_rate) for g in groups if g.expected_rate is not None]
    )
    faults: dict[str, int] = {}
    for row in file.faults:
        reason = f"{NAMES[row.arm]}, {row.expected_kills:g} kills expected: {row.fault}"
        faults[reason] = faults.get(reason, 0) + 1
    ends = sorted(row.ended_at for row in file.rows)
    return Results(
        conditions=conditions,
        first_job_ended_at=ends[0],
        last_job_ended_at=ends[-1],
        jobs=len(file.rows),
        confidence=CONFIDENCE_OF_INTERVALS,
        groups=tuple(groups),
        fit_p_value=p_value,
        fits_the_formula=p_value >= FIT_IS_REJECTED_BELOW,
        surprises=tuple(
            Surprise(arm=row.arm, expected_kills=row.expected_kills, seed=row.seed, what=what)
            for row in file.rows
            if (what := surprise_in(row, script))
        ),
        faults=faults,
        most_jobs_at_once=max(row.at_once for row in file.rows),
    )


def _group(arm: Arm, rate: float, rows: Sequence[Row]) -> Group:
    results = [row.result for row in rows]
    done = [result for result in results if result.is_completed]
    low, high = wilson(len(done), len(results))
    clean_run = results[0].budget // 2
    waits = sorted(
        kill.seconds_until_next_request
        for result in results
        for kill in result.kills
        if kill.seconds_until_next_request is not None
    )
    return Group(
        arm=arm,
        expected_kills=rate,
        jobs=len(results),
        completed=len(done),
        low=low,
        high=high,
        expected_rate=expected_without_checkpoints(rate, clean_run)
        if arm == "without_checkpoints"
        else None,
        ran_out_of_budget=sum(r.ran_out_of_budget for r in results),
        ended_wrong=sum(not r.is_completed and not r.ran_out_of_budget for r in results),
        kills=sum(len(r.kills) for r in results),
        extra_requests_mean=round(statistics.fmean(r.requests - clean_run for r in done), 1)
        if done
        else None,
        seconds_to_go_on_median=statistics.median(waits) if waits else None,
        seconds_to_go_on_p90=waits[int(0.9 * (len(waits) - 1))] if waits else None,
    )


def write(results: Results, folder: Path) -> Sequence[Path]:
    for_programs = folder / "kill-benchmark-results.json"
    for_people = folder / "kill-benchmark-results.md"
    for_programs.write_text(json.dumps(results.model_dump(mode="json"), indent=2) + "\n")
    for_people.write_text(as_markdown(results))
    return [for_programs, for_people]


def as_markdown(results: Results) -> str:
    conditions = results.conditions
    lines = ["# Results of the kill benchmark", ""]
    if conditions.is_trial:
        lines += ["**This was a trial, with other seeds. It doesn't count.**", ""]
    if not results.fits_the_formula:
        lines += [
            "**Something is wrong with this benchmark:** without checkpoints, the counts don't fit "
            f"the formula (p = {results.fit_p_value:.2g}). Don't use the numbers below.",
            "",
        ]
    lines += [
        "How many jobs ended with exactly the right result when workers were killed at random. "
        "Everything was real but the model, which followed a script. Without checkpoints, a killed "
        "job starts again at the first filing, which is a simple baseline. What was measured and "
        "why is in the [protocol](../kill-benchmark-protocol.md).",
        "",
        "| Expected kills in a clean run | Arm | Finished | 95% interval | By the formula "
        "| Extra requests, on average | Seconds to go on, median |",
        "|---|---|---|---|---|---|---|",
        *(_row(group) for group in results.groups),
        "",
        "- **Extra requests** are those of finished jobs beyond the "
        f"{conditions.clean_run} of a clean run. Each job could make {conditions.budget}.",
        "- **Seconds to go on** are from a kill to the next model request. "
        f"{conditions.stalled_after_seconds} of them pass before a silent worker counts as dead. "
        "By default that is 60.",
        f"- **Each job against its own kills:** {_surprises(results)}",
        f"- **The arithmetic:** all four counts without checkpoints together "
        f"{'fit' if results.fits_the_formula else 'do not fit'} the formula "
        f"(p = {results.fit_p_value:.2g}, and below {FIT_IS_REJECTED_BELOW} they wouldn't).",
        f"- **Ended wrong:** {_wrong(results)}",
        f"- **Kills that landed:** {sum(g.kills for g in results.groups):,}.",
        f"- **Run again:** {_faults(results)}",
        "",
        "## Conditions",
        "",
        "| What | Value |",
        "|---|---|",
        *(f"| {name} | {value} |" for name, value in _conditions(results)),
        "",
        "Every job is a line in [kill-benchmark-jobs.jsonl](kill-benchmark-jobs.jsonl).",
    ]
    return "\n".join(lines) + "\n"


def _row(group: Group) -> str:
    def shown(value: Any, form: str) -> str:
        return "" if value is None else format(value, form)

    return (
        f"| {group.expected_kills:g} | {NAMES[group.arm]} | {group.completed} of {group.jobs} "
        f"| {group.low:.1%} to {group.high:.1%} | {shown(group.expected_rate, '.1%')} "
        f"| {shown(group.extra_requests_mean, '.1f')} "
        f"| {shown(group.seconds_to_go_on_median, '.1f')} |"
    )


def _wrong(results: Results) -> str:
    wrong = {NAMES[arm]: sum(g.ended_wrong for g in results.groups if g.arm == arm) for arm in ARMS}
    if not any(wrong.values()):
        return "no job. Every one that didn't finish had run out of its budget."
    return ", ".join(f"{number} {name.lower()}" for name, number in wrong.items()) + (
        ". These had budget left, and ended with a wrong result or a failure."
    )


def _surprises(results: Results) -> str:
    if not results.surprises:
        return (
            "every job took exactly the requests, and ended exactly as, its kills and the script "
            "alone say."
        )
    listed = (
        f"{NAMES[s.arm].lower()}, {s.expected_kills:g} kills expected, seed {s.seed}: {s.what}"
        for s in results.surprises
    )
    return f"{len(results.surprises)} went otherwise. They count as they ended.\n  - " + (
        "\n  - ".join(listed)
    )


def _faults(results: Results) -> str:
    if not results.faults:
        return "no job."
    return "; ".join(f"{count} times: {fault}" for fault, count in results.faults.items())


def _conditions(results: Results) -> Sequence[tuple[str, str]]:
    conditions = results.conditions
    first, last = conditions.seeds
    return [
        ("Commit", f"`{conditions.commit}`"),
        ("Commit of the data", f"`{conditions.data_commit}`"),
        ("SHA-256 of the protocol", f"`{conditions.protocol_sha256}`"),
        ("Jobs", f"{results.jobs}"),
        ("Seeds", f"{first} to {last}, at each rate in each arm"),
        (
            "Ran",
            f"{show_time(results.first_job_ended_at)} to {show_time(results.last_job_ended_at)}",
        ),
        ("Jobs side by side", f"up to {results.most_jobs_at_once}"),
        *conditions.versions.items(),
        *conditions.computer.items(),
    ]
