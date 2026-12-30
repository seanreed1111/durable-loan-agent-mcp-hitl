"""Runs the agent over the filings of a loan, with the Claude Agent SDK as its loop.

The agent works through the filings in one conversation, one message for each. Whether a filing is
done is decided by asking the loan book, not by what the agent says. Later phases save progress
after each filing. For now, a run that stops has to be started again, which is safe: everything
that was submitted stays, and the same proposal again changes nothing.
"""

from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeSDKClient,
    ClaudeSDKError,
    ResultMessage,
    SystemMessage,
    TextBlock,
)

from loan_desk.agent.launcher import MANAGED_SETTINGS
from loan_desk.agent.options import ALLOWED_TOOLS, ModelConnection, ServerUrls, agent_options
from loan_desk.agent.prompts import filing_prompt
from loan_desk.loanbook.models import Actor, ChangeSet
from loan_desk.mcp_client import McpApprovalBook, McpFilings
from loan_desk.ports import AgentReport, Filing


class AgentStopped(Exception):
    """The agent ended without finishing a filing."""


class SdkAgentRunner:
    """An AgentRunner. It has no database connection: all it can reach is the two servers."""

    def __init__(
        self, model: ModelConnection, servers: ServerUrls, *, working_folder: Path
    ) -> None:
        self._model = model
        self._servers = servers
        self._working_folder = working_folder

    async def run(self, actor: Actor, job_id: UUID, loan_id: str) -> AgentReport:
        _check_computer()
        filings = await McpFilings(self._servers.filings, actor).list_filings(loan_id)
        self._working_folder.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="loan-desk-") as config_folder:
            options = agent_options(
                self._model,
                self._servers,
                actor,
                job_id,
                working_folder=self._working_folder,
                config_folder=Path(config_folder),
            )
            try:
                async with ClaudeSDKClient(options) as client:
                    for filing in filings:
                        await client.query(filing_prompt(loan_id, filing))
                        said = await _finish_turn(client, filing)
                        await self._submitted(actor, job_id, loan_id, filing, said)
            except ClaudeSDKError as error:
                raise AgentStopped(f"Claude Code stopped: {error}") from error
        # Asked again, because a later turn may have withdrawn what an earlier one submitted.
        change_sets = [
            await self._submitted(actor, job_id, loan_id, filing, "") for filing in filings
        ]
        return AgentReport(change_sets=tuple(change_sets))

    async def _submitted(
        self, actor: Actor, job_id: UUID, loan_id: str, filing: Filing, said: str
    ) -> ChangeSet:
        """What the job has submitted for the filing, from the loan book."""
        everything = await McpApprovalBook(self._servers.loan_book, actor).get_change_sets(loan_id)
        own = [
            change_set
            for change_set in everything
            if change_set.job_id == job_id
            and change_set.proposed_by == actor.subject
            and change_set.document_id == filing.document_id
            and change_set.status not in ("draft", "withdrawn")
        ]
        if not own:
            raise AgentStopped(
                f"The agent stopped with nothing submitted for {filing.document_id}. "
                f"It said: {said or 'nothing'}"
            )
        return max(own, key=lambda change_set: change_set.revision)


async def _finish_turn(client: ClaudeSDKClient, filing: Filing) -> str:
    """Wait for the end of the turn, and return the last thing the agent said."""
    said = ""
    async for message in client.receive_response():
        if isinstance(message, SystemMessage) and message.subtype == "init":
            _check_tools(message.data.get("tools", []))
        elif isinstance(message, AssistantMessage):
            said = "\n".join(b.text for b in message.content if isinstance(b, TextBlock)) or said
        elif isinstance(message, ResultMessage) and message.is_error:
            raise AgentStopped(
                f"The agent stopped on {filing.document_id} ({message.subtype}): "
                f"{message.result or said or 'no reason given'}"
            )
    return said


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
