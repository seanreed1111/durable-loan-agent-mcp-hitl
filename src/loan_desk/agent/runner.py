"""Runs the agent over the filings of a loan, with the Claude Agent SDK as its loop.

The agent works through the filings in one conversation, one message for each. Whether a filing is
done is decided by asking the loan book, not by what the agent says. Later phases save progress
after each filing. For now, a run that stops has to start again at the first filing, which is safe:
everything that was submitted stays, and the same proposal again changes nothing.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import structlog
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeSDKClient,
    ClaudeSDKError,
    ResultMessage,
    SystemMessage,
    TextBlock,
)

from loan_desk.agent.launcher import MANAGED_SETTINGS
from loan_desk.agent.options import (
    ALLOWED_TOOLS,
    MODEL,
    ModelConnection,
    ServerUrls,
    agent_options,
)
from loan_desk.agent.prompts import filing_prompt
from loan_desk.agent.usage import UsageMeter
from loan_desk.clock import SystemClock
from loan_desk.loanbook.models import Actor, ChangeSet
from loan_desk.mcp_client import McpFilings, McpJobBook
from loan_desk.ports import AgentReport, Filing, ModelUse, RunLog

logger = structlog.get_logger()


class AgentStopped(Exception):
    """The agent ended without finishing a filing."""


class OutOfCredit(AgentStopped):
    """The model can't go on because of money: a limit, a used-up credit, or an error that may
    well be one. Whether to go on is for a person to say, so it isn't a failed attempt."""


class _NoLog:
    async def filing_started(self, document_id: str) -> None: ...

    async def filing_submitted(self, change_set: ChangeSet) -> None: ...

    async def model_used(self, use: ModelUse) -> None: ...


class SdkAgentRunner:
    """An AgentRunner. It has no database connection: all it can reach is the two servers."""

    def __init__(
        self, model: ModelConnection, servers: ServerUrls, *, working_folder: Path
    ) -> None:
        self._model = model
        self._servers = servers
        self._working_folder = working_folder

    async def run(
        self,
        actor: Actor,
        job_id: UUID,
        loan_id: str,
        *,
        log: RunLog | None = None,
        max_usd: Decimal | None = None,
    ) -> AgentReport:
        log = log or _NoLog()
        filings = await McpFilings(self._servers.filings, actor).list_filings(loan_id)
        if not filings:
            raise AgentStopped(f"There are no filings for {loan_id}.")
        submitted = await self._submitted(actor, job_id, loan_id)
        if all(filing.document_id in submitted for filing in filings):
            # Nothing is left for the agent. Starting it would only cost money.
            return _report(filings, submitted)

        _check_computer()
        self._working_folder.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="loan-desk-") as config_folder:
            options = agent_options(
                self._model,
                self._servers,
                actor,
                job_id,
                loan_id,
                working_folder=self._working_folder,
                config_folder=Path(config_folder),
                max_usd=max_usd,
            )
            meter = UsageMeter(MODEL, SystemClock())
            try:
                async with ClaudeSDKClient(options) as client:
                    for filing in filings:
                        await log.filing_started(filing.document_id)
                        await client.query(filing_prompt(loan_id, filing))
                        said = await _finish_turn(client, filing, meter, log)
                        submitted = await self._submitted(actor, job_id, loan_id)
                        report = _report([filing], submitted, said)
                        await log.filing_submitted(report.change_sets[0])
            except ClaudeSDKError as error:
                raise AgentStopped(f"Claude Code stopped: {error}") from error
        # Looked up again, because a later turn may have withdrawn what an earlier one submitted.
        return _report(filings, await self._submitted(actor, job_id, loan_id))

    async def _submitted(self, actor: Actor, job_id: UUID, loan_id: str) -> dict[str, ChangeSet]:
        """What the job has submitted, by filing, from the loan book."""
        everything = await McpJobBook(self._servers.loan_book, actor).get_change_sets(loan_id)
        own = [
            change_set
            for change_set in everything
            if change_set.job_id == job_id
            and change_set.proposed_by == actor.subject
            and change_set.status not in ("draft", "withdrawn")
        ]
        return {s.document_id: s for s in sorted(own, key=lambda change_set: change_set.revision)}


def _report(
    filings: Sequence[Filing], submitted: Mapping[str, ChangeSet], said: str = ""
) -> AgentReport:
    for filing in filings:
        if filing.document_id not in submitted:
            raise AgentStopped(
                f"The agent stopped with nothing submitted for {filing.document_id}. "
                f"It said: {said or 'nothing'}"
            )
    return AgentReport(change_sets=tuple(submitted[filing.document_id] for filing in filings))


async def _finish_turn(
    client: ClaudeSDKClient, filing: Filing, meter: UsageMeter, log: RunLog
) -> str:
    """Wait for the end of the turn, and return the last thing the agent said."""
    said = ""
    async for message in client.receive_response():
        if use := meter.read(message, filing.document_id):
            if not use.model.startswith(MODEL):
                logger.warning("another_model_answered", expected=MODEL, answered=use.model)
            await log.model_used(use)
        if isinstance(message, SystemMessage) and message.subtype == "init":
            _check_tools(message.data.get("tools", []))
        elif isinstance(message, AssistantMessage):
            said = "\n".join(b.text for b in message.content if isinstance(b, TextBlock)) or said
        elif isinstance(message, ResultMessage) and message.is_error:
            problem = OutOfCredit if _is_about_money(message) else AgentStopped
            reason = message.result or "; ".join(message.errors or []) or said or "no reason given"
            kind = "" if message.subtype == "success" else f" ({message.subtype})"
            raise problem(f"The agent stopped on {filing.document_id}{kind}: {reason}")
    return said


def _is_about_money(result: ResultMessage) -> bool:
    """The API's wording for a used-up credit or limit isn't documented in full. So every error
    with a status that it uses for them counts, but for the one that is known to be another."""
    return result.subtype == "error_max_budget_usd" or (
        result.api_error_status in (400, 402, 429) and result.terminal_reason != "prompt_too_long"
    )


def _check_computer() -> None:
    for place in MANAGED_SETTINGS:
        if place.exists():
            raise AgentStopped(
                f"This computer has company settings for Claude Code, in {place}. They could send "
                "the agent's requests to another address, so the agent doesn't start here."
            )


def _check_tools(tools: Sequence[str]) -> None:
    """The agent must have exactly the tools it is meant to have, or it doesn't start."""
    if missing := set(ALLOWED_TOOLS) - set(tools):
        raise AgentStopped(f"The agent can't reach these tools: {', '.join(sorted(missing))}")
    if extra := set(tools) - set(ALLOWED_TOOLS):
        raise AgentStopped(f"The agent has tools it shouldn't have: {', '.join(sorted(extra))}")
