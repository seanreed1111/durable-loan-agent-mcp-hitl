"""Runs the agent on one filing, with the Claude Agent SDK as its loop.

Each filing gets a Claude Code process of its own. It resumes the conversation of the one before, or
of a worker that was killed, if the caller says so. ``jobs/filing_loop.py`` goes from filing to
filing, and decides by the loan book whether one is done, not by what the agent says.
"""

from collections.abc import Callable, Sequence
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import structlog
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    MirrorErrorMessage,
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
from loan_desk.auth.oauth_apps import AGENT_TOKENS_LAST
from loan_desk.auth.scopes import TOOL_SCOPES
from loan_desk.clock import SystemClock
from loan_desk.jobs.faults import Faults, hooks_that_hold
from loan_desk.loanbook.models import Actor
from loan_desk.ports import Checkpoint, FilingTask, RunLog, TokenSource

logger = structlog.get_logger()


class AgentStopped(Exception):
    """The agent can't go on, and trying again wouldn't help."""


class TryFailed(AgentStopped):
    """This try at a filing went wrong. Another one, in a new conversation, may work."""


class OutOfCredit(AgentStopped):
    """The model can't go on because of money: a limit, a used-up credit, or an error that may
    well be one. Whether to go on is for a person to say, so it isn't a failed try."""


class SdkAgentRunner:
    """An AgentRunner. It has no database connection of its own: all that the agent can reach is
    the two servers and the checkpoint."""

    def __init__(
        self,
        model: ModelConnection,
        servers: ServerUrls,
        sign_ins: Callable[[Actor], TokenSource],
        *,
        working_folder: Path,
        compact_window: int,
        faults: Faults | None = None,
    ) -> None:
        self._model = model
        self._servers = servers
        self._sign_ins = sign_ins
        self._working_folder = working_folder
        self._compact_window = compact_window
        self._faults = faults

    async def work_on(
        self,
        task: FilingTask,
        checkpoint: Checkpoint,
        log: RunLog,
        *,
        max_usd: Decimal | None = None,
    ) -> str:
        _check_computer()
        sign_in = self._sign_ins(task.run.actor)
        tokens = {
            server: await sign_in.token(server, good_for=AGENT_TOKENS_LAST)
            for server in TOOL_SCOPES
        }
        if any(token.actor.subject != task.run.actor.subject for token in tokens.values()):
            raise AgentStopped("The agent's sign-in isn't of the person whose job this is.")
        self._working_folder.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="loan-desk-") as config_folder:
            options = agent_options(
                self._model,
                self._servers,
                task.run,
                tokens,
                checkpoint,
                session=task.session,
                transcripts=log.transcripts,
                working_folder=self._working_folder,
                config_folder=Path(config_folder),
                compact_window=self._compact_window,
                max_usd=max_usd,
                hooks=hooks_that_hold(self._faults, task) if self._faults else None,
            )
            said = await _hold_conversation(options, task, log)
        return said


async def _hold_conversation(options: ClaudeAgentOptions, task: FilingTask, log: RunLog) -> str:
    try:
        client = await _open(options)
        try:
            await client.query(filing_prompt(task))
            return await _finish_turn(client, task.filing.document_id, log)
        finally:
            await client.disconnect()
    except ClaudeSDKError as error:
        raise TryFailed(f"Claude Code stopped: {error}") from error


async def _open(options: ClaudeAgentOptions) -> ClaudeSDKClient:
    """Start Claude Code. Only the start loads the stored conversation, so whatever goes wrong here
    may not happen again without it."""
    client = ClaudeSDKClient(options)
    try:
        await client.connect()
    except ClaudeSDKError:
        raise
    except Exception as error:  # the SDK gives an error of the store as a RuntimeError
        logger.warning("claude_code_did_not_start", exc_info=True)
        raise TryFailed(
            f"Claude Code didn't start ({type(error).__name__}). The worker's log says why."
        ) from error
    return client


async def _finish_turn(client: ClaudeSDKClient, document_id: str, log: RunLog) -> str:
    """Wait for the end of the turn, and return the last thing the agent said."""
    said = ""
    meter = UsageMeter(MODEL, SystemClock())
    async for message in client.receive_response():
        if use := meter.read(message, document_id):
            if not use.model.startswith(MODEL):
                logger.warning("another_model_answered", expected=MODEL, answered=use.model)
            await log.model_used(use)
        if isinstance(message, MirrorErrorMessage):
            # The stored conversation has a hole now. This one goes on, but nobody should resume it.
            logger.warning("transcript_not_saved", document_id=document_id, problem=message.error)
            await log.forget_session()
        elif isinstance(message, SystemMessage) and message.subtype == "init":
            _check_tools(message.data.get("tools", []))
        elif isinstance(message, AssistantMessage):
            said = "\n".join(b.text for b in message.content if isinstance(b, TextBlock)) or said
        elif isinstance(message, ResultMessage) and message.is_error:
            problem = OutOfCredit if _is_about_money(message) else TryFailed
            reason = message.result or "; ".join(message.errors or []) or said or "no reason given"
            kind = "" if message.subtype == "success" else f" ({message.subtype})"
            raise problem(f"The agent stopped on {document_id}{kind}: {reason}")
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
