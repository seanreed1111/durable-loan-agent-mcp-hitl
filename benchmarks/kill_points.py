"""When a worker is killed, and where. The protocol is in kill-benchmark-protocol.md.

Everything here follows from a kill rate and a seed. So the same seed gives the same kill points, on
any computer, and both arms of the benchmark get the same ones.
"""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

# The tools that change the loan book. Only there can a worker die between a write and its answer.
WRITES = frozenset({"mcp__loanbook__propose_changes", "mcp__loanbook__submit_change_set"})


class Where(StrEnum):
    AT_THE_REQUEST = "at_the_request"  # the model never answers
    IN_THE_TOOL_CALL = "in_the_tool_call"  # the call arrives, and is never done
    AFTER_THE_WRITE = "after_the_write"  # the loan book has it, and the agent never hears so


@dataclass(frozen=True)
class KillPoint:
    """The worker dies at this model request. ``place`` says where, from 0 up to 1."""

    request: int  # of the whole job, from 1
    place: float

    def where(self, tool: str | None) -> Where:
        """Each place that there is for the model's answer is as likely as the others. ``tool`` is
        what the model wants to call, or None if it only says something."""
        places = [Where.AT_THE_REQUEST]
        if tool is not None:
            places.append(Where.IN_THE_TOOL_CALL)
        if tool in WRITES:
            places.append(Where.AFTER_THE_WRITE)
        return places[int(self.place * len(places))]


class KillPlan(Protocol):
    """Decides which model requests of a job end with a kill."""

    def at(self, request: int) -> KillPoint | None: ...


class NoKills:
    def at(self, request: int) -> KillPoint | None:
        return None


class TheseKills:
    """For tests that choose."""

    def __init__(self, *points: KillPoint) -> None:
        self._points = {point.request: point for point in points}

    def at(self, request: int) -> KillPoint | None:
        return self._points.get(request)


class RandomKills(TheseKills):
    """Every request has the same chance. ``expected`` is how many kills a clean run would meet on
    average, and ``clean_run`` how many requests that has."""

    def __init__(self, expected: float, seed: int, *, clean_run: int, budget: int) -> None:
        super().__init__(*draw(expected, seed, clean_run=clean_run, budget=budget))


def draw(expected: float, seed: int, *, clean_run: int, budget: int) -> Sequence[KillPoint]:
    """Two numbers for each request, whether or not they are used, so that one doesn't move the
    others. Each rate has draws of its own, or its result would depend on those of the others."""
    numbers = random.Random(f"kill benchmark, rate {expected:g}, seed {seed}")
    chance = expected / clean_run
    drawn = ((numbers.random(), numbers.random()) for _ in range(budget))
    return [
        KillPoint(request, place)
        for request, (luck, place) in enumerate(drawn, start=1)
        if luck < chance
    ]
