"""Stops a worker or the job API at a chosen point, so that a test can kill it exactly there.

A fault only holds the worker: it stays at that point and does nothing more. The kill comes from
outside, with a real SIGKILL, and the program can't tell that it is coming. A fault only fires in a
job's first run, or the worker that takes over would be held as well. In the job API it only fires
in the request of whoever decides, and not when somebody else finishes the work.

``DESK_ALLOWS_FAULT_INJECTION`` has to be true, or the settings refuse to load with a fault in them.
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

import structlog
from claude_agent_sdk import HookMatcher
from claude_agent_sdk.types import HookContext, HookEvent, HookInput, HookJSONOutput

from loan_desk.ports import FilingTask, FirstLookTask, JobRun
from loan_desk.settings import FaultPoint, Settings

logger = structlog.get_logger()

# Where the agent passes through the worker: before a tool call, after it but before the model hears
# the answer, or before the conversation is summed up.
_IN_THE_AGENT: Mapping[FaultPoint, tuple[HookEvent, str | None]] = {
    "before_proposal": ("PreToolUse", "mcp__loanbook__propose_changes"),
    "after_proposal": ("PostToolUse", "mcp__loanbook__propose_changes"),
    "before_checkpoint": ("PostToolUse", "mcp__loanbook__submit_change_set"),
    "after_question": ("PostToolUse", "mcp__job__ask_person"),
    "after_note": ("PostToolUse", "mcp__job__save_note"),
    "during_compaction": ("PreCompact", None),
}
_HELD_FOR_SECONDS = 24 * 3600


@dataclass(frozen=True)
class Faults:
    point: FaultPoint
    document_id: str | None = None  # None for the first filing that gets there

    @classmethod
    def of(cls, settings: Settings) -> "Faults | None":
        if not (settings.allows_fault_injection and settings.fault_point):
            return None
        return cls(settings.fault_point, settings.fault_document_id)

    async def reach(self, point: FaultPoint, run: JobRun, document_id: str) -> None:
        """Doesn't come back if this is where the worker should be held."""
        if run.epoch == 1:
            await self.hold(point, document_id, job_id=run.job_id)

    async def hold(self, point: FaultPoint, document_id: str, *, job_id: UUID | None) -> None:
        if point != self.point or self.document_id not in (None, document_id):
            return
        logger.warning("held_by_a_fault", point=point, job_id=str(job_id), document_id=document_id)
        await asyncio.sleep(_HELD_FOR_SECONDS)


def hooks_that_hold(faults: Faults, task: FilingTask) -> dict[HookEvent, list[HookMatcher]]:
    if faults.point not in _IN_THE_AGENT:
        return {}
    event, tool = _IN_THE_AGENT[faults.point]

    async def hold(_: HookInput, __: str | None, ___: HookContext) -> HookJSONOutput:
        await faults.reach(faults.point, task.run, task.filing.document_id)
        return {}

    return {event: [HookMatcher(matcher=tool, hooks=[hold], timeout=_HELD_FOR_SECONDS)]}


def hooks_that_hold_a_first_look(
    faults: Faults, task: FirstLookTask
) -> dict[HookEvent, list[HookMatcher]]:
    """Right before the cheaper model hands in what it has found."""

    async def hold(_: HookInput, __: str | None, ___: HookContext) -> HookJSONOutput:
        await faults.reach("during_first_look", task.run, task.filing.document_id)
        return {}

    if faults.point != "during_first_look":
        return {}
    tool = "mcp__screen__report_passages"
    return {"PreToolUse": [HookMatcher(matcher=tool, hooks=[hold], timeout=_HELD_FOR_SECONDS)]}
