"""How a job should go, worked out from its kills and the agent's script alone, without running it.

With a scripted model and kills that are drawn beforehand, nothing about a job is left to chance,
with checkpoints or without. So every real job can be held against this. Where the two differ,
something happened that wasn't planned, and the results list it.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from benchmarks.kill_points import KillPlan, Where
from loan_desk.agent.scripted import Script

SUBMIT, FINISH = "mcp__loanbook__submit_change_set", "mcp__job__finish_filing"


@dataclass(frozen=True)
class Prediction:
    requests: int
    kills: tuple[tuple[int, Where, str | None], ...]  # request, place, tool
    is_completed: bool


def calls_of(script: Script) -> Sequence[Sequence[str | None]]:
    """What the model answers for each filing, request by request: a tool, or None for a word at the
    end. This is written from the loan's script and not with the scripted model, which it checks."""
    return [
        [
            "mcp__loanbook__list_term_definitions",
            "mcp__filings__get_outline",
            *("mcp__filings__read_section" for _ in {line.source_section for line in filing.lines}),
            "mcp__loanbook__get_terms",
            *(["mcp__loanbook__propose_changes"] if filing.lines else []),
            SUBMIT,
            FINISH,
            None,
        ]
        for filing in script.filings
    ]


def predict(script: Script, plan: KillPlan, budget: int, *, skips_checkpoints: bool) -> Prediction:
    filings = calls_of(script)
    kills: list[tuple[int, Where, str | None]] = []
    request = filing = call = 0
    while filing < len(filings):
        if request == budget:
            return Prediction(budget, tuple(kills), is_completed=False)
        request += 1
        tool, point = filings[filing][call], plan.at(request)
        if point is None:
            call += 1
            if call == len(filings[filing]):
                filing, call = filing + 1, 0
            continue
        where = point.where(tool)
        kills.append((request, where, tool))
        # From its submission on, a filing is done, whatever the agent still wanted to say.
        is_submitted = tool in (FINISH, None) or (tool == SUBMIT and where is Where.AFTER_THE_WRITE)
        filing, call = 0 if skips_checkpoints else filing + is_submitted, 0
    return Prediction(request, tuple(kills), is_completed=True)
