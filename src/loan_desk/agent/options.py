"""How the agent is started: what it may use, what it is told, and what it can't reach.

It gets the tools of the two MCP servers, two more of the job itself, and nothing else: no shell,
no files, no web.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from claude_agent_sdk import ClaudeAgentOptions, HookMatcher, SessionStore
from claude_agent_sdk.types import HookEvent, McpHttpServerConfig

from loan_desk.agent.launcher import write_launcher
from loan_desk.agent.prompts import SYSTEM_PROMPT
from loan_desk.auth.scopes import ServerName
from loan_desk.mcp_client import request_headers
from loan_desk.mcp_servers.job import job_server
from loan_desk.ports import Checkpoint, JobRun, Session, Token

MODEL = "claude-opus-5-5"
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
)
# The servers offer these too, and leaving them off the list above isn't enough: the model would
# still see them. A test compares both lists with what the servers offer.
HIDDEN_TOOLS = (
    "mcp__loanbook__decide_change_set",
    "mcp__loanbook__renew_change_set",
    "mcp__loanbook__start_run",
)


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
    system_prompt: str = SYSTEM_PROMPT,
    max_usd: Decimal | None = None,
    hooks: Mapping[HookEvent, list[HookMatcher]] | None = None,
) -> ClaudeAgentOptions:
    """``working_folder`` is named near the start of every request, and a transcript is found by it.
    So all workers use the same one. ``config_folder`` is new for each filing, so that nothing is
    left over from another."""
    headers: dict[ServerName, dict[str, str]] = {}
    values: dict[str, str] = {}
    for server, token in tokens.items():
        headers[server], its_values = _headers_from_env(
            server, request_headers(token, run.job_id, run.loan_id, run.epoch)
        )
        values |= its_values
    session_id = str(session.session_id)
    env = {
        **values,
        # All four ways to sign in, set or blanked, whatever the shell holds.
        "ANTHROPIC_API_KEY": model.api_key,
        "ANTHROPIC_AUTH_TOKEN": "",
        "ANTHROPIC_BASE_URL": model.base_url,
        "CLAUDE_CODE_OAUTH_TOKEN": "",
        "CLAUDE_CONFIG_DIR": str(config_folder),
        "HOME": str(config_folder),  # away from other sign-ins on this computer
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "ENABLE_TOOL_SEARCH": "false",
        "FORCE_PROMPT_CACHING_5M": "1",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    }
    return ClaudeAgentOptions(
        model=MODEL,
        effort="medium",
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
        hooks=dict(hooks) if hooks else None,
        max_turns=MAX_TURNS,
        max_budget_usd=None if max_usd is None else float(max_usd),
        include_partial_messages=True,  # the only place with the real token counts
        cwd=working_folder,
        env=env,
        cli_path=write_launcher(config_folder, env),
    )


def _headers_from_env(
    server: ServerName, headers: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """The headers with ``${NAME}`` for each value, and those values as environment variables.

    A value written into the configuration itself would show in the computer's process list, and
    one of them is a token.
    """
    prefix = f"DESK_{server.upper()}_HEADER_"
    variables = {name: prefix + name.upper().replace("-", "_") for name in headers}
    return (
        {name: f"${{{variable}}}" for name, variable in variables.items()},
        {variables[name]: value for name, value in headers.items()},
    )
