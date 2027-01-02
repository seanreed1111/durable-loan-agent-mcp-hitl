"""How the agent is started: what it may use, what it is told, and what it can't reach.

It gets the tools of the two MCP servers, four more of the job itself, and nothing else: no shell,
no files, no web. Once it has asked a person about a filing, it can't propose anything for it until
there is an answer, not even while it works on another filing. That is for the worker to say, so it
holds however much of the conversation is left.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import structlog
from claude_agent_sdk import ClaudeAgentOptions, HookMatcher, SessionStore
from claude_agent_sdk.types import (
    HookContext,
    HookEvent,
    HookInput,
    HookJSONOutput,
    McpHttpServerConfig,
)

from loan_desk.agent.compaction import compaction_hooks
from loan_desk.agent.launcher import write_launcher
from loan_desk.agent.prompts import SYSTEM_PROMPT
from loan_desk.agent.router import EFFORT, MODEL
from loan_desk.auth.scopes import ServerName
from loan_desk.mcp_client import request_headers
from loan_desk.mcp_servers.job import job_server
from loan_desk.ports import Checkpoint, JobRun, Session, Token
from loan_desk.settings import Effort

MAX_TURNS = 100  # for one filing

ALLOWED_TOOLS = (
    "mcp__filings__list_filings",
    "mcp__filings__get_outline",
    "mcp__filings__read_section",
    "mcp__filings__search_filings",
    "mcp__filings__compare_section",
    "mcp__loanbook__list_term_definitions",
    "mcp__loanbook__get_term_history",
    "mcp__loanbook__get_terms",
    "mcp__loanbook__get_change_sets",
    "mcp__loanbook__propose_changes",
    "mcp__loanbook__submit_change_set",
    "mcp__loanbook__withdraw_change_set",
    "mcp__job__get_job_state",
    "mcp__job__finish_filing",
    "mcp__job__save_note",
    "mcp__job__ask_person",
)
# The servers offer these too, and leaving them off the list above isn't enough: the model would
# still see them. A test compares both lists with what the servers offer.
HIDDEN_TOOLS = (
    "mcp__filings__has_quote",
    "mcp__filings__flag_sections",
    "mcp__loanbook__decide_change_set",
    "mcp__loanbook__renew_change_set",
    "mcp__loanbook__start_run",
)
# What the agent can change in the loan book.
_PROPOSING = "mcp__loanbook__(propose_changes|submit_change_set|withdraw_change_set)"

logger = structlog.get_logger()


@dataclass(frozen=True)
class ModelConnection:
    """Where the model is, and the key that pays for it."""

    base_url: str
    api_key: str


@dataclass(frozen=True)
class ServerUrls:
    filings: str
    loan_book: str


def agent_options(
    model: ModelConnection,
    servers: ServerUrls,
    run: JobRun,
    tokens: Mapping[ServerName, Token],
    checkpoint: Checkpoint,
    *,
    session: Session,
    transcripts: SessionStore,
    working_folder: Path,
    config_folder: Path,
    compact_window: int,
    system_prompt: str = SYSTEM_PROMPT,
    max_usd: Decimal | None = None,
    hooks: Mapping[HookEvent, list[HookMatcher]] | None = None,
    model_name: str = MODEL,
    effort: Effort = EFFORT,
) -> ClaudeAgentOptions:
    """``working_folder`` is named near the start of every request, and a transcript is found by it.
    So all workers use the same one. ``config_folder`` is new for each filing, so that nothing is
    left over from another. ``compact_window`` is how many tokens Claude Code may take the model's
    memory for. It sums up the conversation about 33,000 tokens before that."""
    headers, values = headers_from_env(run, tokens)
    session_id = str(session.session_id)
    env = claude_env(model, config_folder, compact_window) | values
    return ClaudeAgentOptions(
        model=model_name,
        effort=effort,
        system_prompt=system_prompt,
        verbatim_prompts=True,
        tools=[],
        allowed_tools=list(ALLOWED_TOOLS),
        disallowed_tools=list(HIDDEN_TOOLS),
        permission_mode="dontAsk",
        setting_sources=[],
        skills=[],
        strict_mcp_config=True,
        mcp_servers={
            "filings": McpHttpServerConfig(
                type="http", url=servers.filings, headers=headers["filings"]
            ),
            "loanbook": McpHttpServerConfig(
                type="http", url=servers.loan_book, headers=headers["loanbook"]
            ),
            "job": job_server(checkpoint),
        },
        session_id=None if session.is_resumed else session_id,
        resume=session_id if session.is_resumed else None,
        session_store=transcripts,
        session_store_flush="eager",  # each line at once, or a kill would lose the whole filing
        hooks=_together(hooks or {}, compaction_hooks(checkpoint), _gate(checkpoint)),
        max_turns=MAX_TURNS,
        max_budget_usd=None if max_usd is None else float(max_usd),
        include_partial_messages=True,  # the only place with the real token counts
        cwd=working_folder,
        env=env,
        cli_path=write_launcher(config_folder, env),
    )


def _together(
    *several: Mapping[HookEvent, list[HookMatcher]],
) -> dict[HookEvent, list[HookMatcher]]:
    found: dict[HookEvent, list[HookMatcher]] = {}
    for hooks in several:
        for event, matchers in hooks.items():
            found.setdefault(event, []).extend(matchers)
    return found


def _gate(checkpoint: Checkpoint) -> Mapping[HookEvent, list[HookMatcher]]:
    """The agent is told to stop once it has asked a person. This makes sure that it can't guess the
    answer after all, or say that the filing changes nothing."""

    async def refuse(call: HookInput, _: str | None, __: HookContext) -> HookJSONOutput:
        assert call["hook_event_name"] == "PreToolUse"
        try:
            why = await checkpoint.why_not_propose(str(call["tool_input"].get("document_id")))
        except Exception:  # Claude Code would let the call through
            logger.exception("gate_failed")
            why = "It can't be checked now whether a person is asked about this. Try again."
        if why is None:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": why,
            }
        }

    return {"PreToolUse": [HookMatcher(matcher=_PROPOSING, hooks=[refuse])]}


def claude_env(model: ModelConnection, config_folder: Path, compact_window: int) -> dict[str, str]:
    """What every Claude Code of the desk is started with."""
    return {
        # All four ways to sign in, set or blanked, whatever the shell holds.
        "ANTHROPIC_API_KEY": model.api_key,
        "ANTHROPIC_AUTH_TOKEN": "",
        "ANTHROPIC_BASE_URL": model.base_url,
        "CLAUDE_CODE_OAUTH_TOKEN": "",
        "CLAUDE_CONFIG_DIR": str(config_folder),
        "HOME": str(config_folder),  # away from other sign-ins on this computer
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(compact_window),
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",  # what it knows is in the database
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "ENABLE_TOOL_SEARCH": "false",
        "FORCE_PROMPT_CACHING_5M": "1",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    }


def headers_from_env(
    run: JobRun, tokens: Mapping[ServerName, Token]
) -> tuple[dict[ServerName, dict[str, str]], dict[str, str]]:
    """For each server, the headers with ``${NAME}`` for each value, and for all of them together
    those values as environment variables.

    A value written into the configuration itself would show in the computer's process list, and
    one of them is a token.
    """
    headers: dict[ServerName, dict[str, str]] = {}
    values: dict[str, str] = {}
    for server, token in tokens.items():
        prefix = f"DESK_{server.upper()}_HEADER_"
        own = request_headers(token, run.job_id, run.loan_id, run.epoch)
        variables = {name: prefix + name.upper().replace("-", "_") for name in own}
        headers[server] = {name: f"${{{variable}}}" for name, variable in variables.items()}
        values |= {variables[name]: value for name, value in own.items()}
    return headers, values
