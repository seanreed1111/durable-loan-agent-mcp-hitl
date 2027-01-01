"""Where results are kept: one line for each job, written as soon as the job is over.

So the benchmark can be stopped at any time, and goes on where it was. The first line says under
which conditions the jobs ran. Jobs under other conditions can't be added to the same file.
"""

import json
import os
from collections.abc import Sequence
from pathlib import Path

from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError

from benchmarks.one_job import Arm, JobResult


class WrongFile(Exception):
    """This file can't be gone on with. The message says why."""


class Conditions(BaseModel):
    """What has to be the same for all jobs in a file."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    is_trial: bool
    commit: str
    protocol_sha256: str
    data_commit: str
    clean_run: int
    budget: int
    expected_kills: tuple[float, ...]
    seeds: tuple[int, int]  # the first and the last
    stalled_after_seconds: int
    versions: dict[str, str]
    computer: dict[str, str]


class Row(BaseModel):
    """One job, and what it was given."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    arm: Arm
    expected_kills: float
    seed: int
    ended_at: AwareDatetime
    at_once: int  # how many jobs ran side by side
    result: JobResult

    @property
    def key(self) -> tuple[Arm, float, int]:
        return self.arm, self.expected_kills, self.seed


class FaultRow(BaseModel):
    """A job without a result, because the benchmark itself went wrong. It is run again."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    arm: Arm
    expected_kills: float
    seed: int
    ended_at: AwareDatetime
    fault: str


class ResultsFile:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.conditions: Conditions | None = None
        self.rows: list[Row] = []
        self.faults: list[FaultRow] = []
        if path.exists():
            self._read()

    def _read(self) -> None:
        raw = self.path.read_bytes()
        lines = raw.decode().splitlines()
        if lines and not raw.endswith(b"\n"):  # the computer stopped in the middle of it
            lines.pop()
            self._write_again(lines)
        if not lines:
            return
        try:
            self.conditions = Conditions.model_validate_json(lines[0])
            for line in lines[1:]:
                if "fault" in json.loads(line):
                    self.faults.append(FaultRow.model_validate_json(line))
                else:
                    self.rows.append(Row.model_validate_json(line))
        except ValidationError as error:
            raise WrongFile(f"{self.path} can't be read: {error}") from error
        if len({row.key for row in self.rows}) < len(self.rows):
            raise WrongFile(f"{self.path} has two results for the same job.")

    def _write_again(self, lines: Sequence[str]) -> None:
        fresh = self.path.with_suffix(".tmp")
        fresh.write_text("".join(f"{line}\n" for line in lines))
        fresh.replace(self.path)

    def begin(self, conditions: Conditions) -> None:
        """Start the file, or make sure that it was started under the same conditions."""
        if self.conditions is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.conditions = conditions
            self._append(conditions)
            return
        # Another computer only changes how long things take.
        before = self.conditions.model_dump(exclude={"computer"})
        now = conditions.model_dump(exclude={"computer"})
        if changed := [name for name in now if now[name] != before[name]]:
            raise WrongFile(
                f"{self.path} was begun under other conditions: {', '.join(changed)}. Go back to "
                f"commit {self.conditions.commit} to go on with it, or move the file away to start "
                "over."
            )

    def add(self, row: Row | FaultRow) -> None:
        if isinstance(row, FaultRow):
            self.faults.append(row)
        else:
            self.rows.append(row)
        self._append(row)

    def _append(self, entry: BaseModel) -> None:
        with self.path.open("a", encoding="utf-8") as file:
            file.write(entry.model_dump_json() + "\n")
            file.flush()
            os.fsync(file.fileno())
