"""How the agent is started: what it may use, what it is told, and what it can't reach.

It gets the tools of the two MCP servers and nothing else: no shell, no files, no web.
"""

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from claude_agent_sdk import ClaudeAgentOptions
from claude_agent_sdk.types import McpHttpServerConfig

from loan_desk.agent.launcher import write_launcher
from loan_desk.agent.prompts import SYSTEM_PROMPT
from loan_desk.loanbook.models import Actor
from loan_desk.mcp_client import identity_headers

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
)
# The servers offer these too, and leaving them off the list above isn't enough: the model would
# still see them. A test compares both lists with what the servers offer.
HIDDEN_TOOLS = ("mcp__loanbook__decide_change_set",)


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
    actor: Actor,
    job_id: UUID,
    loan_id: str,
    *,
    working_folder: Path,
    config_folder: Path,
    system_prompt: str = SYSTEM_PROMPT,
    max_usd: Decimal | None = None,
) -> ClaudeAgentOptions:
    """``working_folder`` is named near the start of every request, so all workers use the same
    one. ``config_folder`` is new for each run, so that nothing is left over from another."""
    names, values = _headers_from_env(identity_headers(actor, job_id, loan_id))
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
            "filings": McpHttpServerConfig(type="http", url=servers.filings, headers=names),
            "loanbook": McpHttpServerConfig(type="http", url=servers.loan_book, headers=names),
        },
        max_turns=MAX_TURNS,
        max_budget_usd=None if max_usd is None else float(max_usd),
        include_partial_messages=True,  # the only place with the real token counts
        cwd=working_folder,
        env=env,
        cli_path=write_launcher(config_folder, env),
    )


def _headers_from_env(headers: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """The headers with ``${NAME}`` for each value, and those values as environment variables.

    A value written into the configuration itself would show in the computer's process list.
    That matters once a header holds a token, in phase 6.
    """
    variables = {name: "DESK_HEADER_" + name.upper().replace("-", "_") for name in headers}
    return (
        {name: f"${{{variable}}}" for name, variable in variables.items()},
        {variables[name]: value for name, value in headers.items()},
    )
