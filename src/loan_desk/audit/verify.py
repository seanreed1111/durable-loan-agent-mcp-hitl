"""Checks that nobody has changed the audit log since its rows were written.

Each row has a hash of all its other columns, and one of these is the hash of the row before. This
works every hash out again, in Python and from the rows alone, so it doesn't rely on the function
in the database that made them. A changed row no longer fits its own hash. If a row is taken out,
put in or moved, the next one no longer follows on the one before it.

Two things don't show that way. If the end of the log is cut off, what is left still fits. And
somebody who owns the database could write all rows again, with new hashes. Both show when you have
kept the last hash from an earlier look, somewhere else, and that hash isn't in the log any more.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from loan_desk.audit.trace import reading

BEFORE_THE_FIRST = "0" * 64
MOST_PROBLEMS = 10  # after that, it only counts them


@dataclass(frozen=True)
class Checked:
    """What a look at the whole log found."""

    rows: int
    last_sha256: str
    problems: tuple[str, ...]  # the first few
    problem_count: int
    rows_before_chain: int  # written by an earlier version, and given their hashes later
    rows_since_expected: int | None  # None if the expected hash isn't in the log

    @property
    def is_intact(self) -> bool:
        return not self.problem_count


def canonical_json(data: Any) -> str:
    """Keys in order, no spaces, and numbers exactly as the database writes them."""
    if isinstance(data, Mapping):
        pairs = (f"{canonical_json(key)}:{canonical_json(data[key])}" for key in sorted(data))
        return "{" + ",".join(pairs) + "}"
    if isinstance(data, list):
        return "[" + ",".join(map(canonical_json, data)) + "]"
    if isinstance(data, Decimal):
        return f"{data:f}"
    return json.dumps(data, ensure_ascii=False)


def row_sha256(row: Mapping[str, Any]) -> str:
    """The hash that a row should have."""
    covered = {name: value for name, value in row.items() if name != "row_sha256"}
    return hashlib.sha256(canonical_json(covered).encode()).hexdigest()


def read_row(raw: str) -> dict[str, Any]:
    return json.loads(raw, parse_int=Decimal, parse_float=Decimal)


async def check_log(engine: AsyncEngine, expected_last: str | None = None) -> Checked:
    """Go through all rows, oldest first."""
    rows, before, last_id = 0, BEFORE_THE_FIRST, "nothing"
    problems: list[str] = []
    problem_count = rows_before_chain = 0
    seen_expected_at = 0 if expected_last == BEFORE_THE_FIRST else None

    def note(problem: str) -> None:
        nonlocal problem_count
        problem_count += 1
        if len(problems) < MOST_PROBLEMS:
            problems.append(problem)

    async with reading(engine) as conn:
        # One row at a time: the log is never emptied, so it can get long.
        found = await conn.stream(
            text(
                """
                SELECT event_id, prev_sha256, row_sha256, to_jsonb(e)::text AS whole_row
                FROM audit.events e ORDER BY event_id
                """
            )
        )
        async for event_id, previous, own, whole_row in found:
            rows += 1
            if previous != before:
                note(
                    f"Row {event_id} doesn't follow on {last_id}, the one before it. "
                    "A row was taken out, put in or moved here, or its hash was changed."
                )
            try:
                row = read_row(whole_row)
                if own != row_sha256(row):
                    note(f"Row {event_id} was changed after it was written.")
                if (row["server"], row["tool"]) == ("audit", "begin_chain"):
                    rows_before_chain = rows - 1
            except (ValueError, RecursionError) as error:  # one such row mustn't hide the others
                note(f"Row {event_id} can't be read ({type(error).__name__}).")
            before, last_id = own, f"row {event_id}"
            if before == expected_last:
                seen_expected_at = rows
    return Checked(
        rows=rows,
        last_sha256=before,
        problems=tuple(problems),
        problem_count=problem_count,
        rows_before_chain=rows_before_chain,
        rows_since_expected=None if seen_expected_at is None else rows - seen_expected_at,
    )
