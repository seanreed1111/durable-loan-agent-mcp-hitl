import json
from pathlib import Path
from uuid import UUID

from loan_desk.agent.options import HIDDEN_TOOLS, ModelConnection, ServerUrls, agent_options
from loan_desk.mcp_servers.identity import typed_actor

SIGN_IN = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_OAUTH_TOKEN",
)


def _options(name: str = "Alice"):
    return agent_options(
        ModelConnection(base_url="http://127.0.0.1:1", api_key="sk-ant-FAKEFAKEFAKE"),
        ServerUrls(filings="http://127.0.0.1:2/mcp", loan_book="http://127.0.0.1:3/mcp"),
        typed_actor(name),
        UUID(int=1),
        working_folder=Path("/work"),
        config_folder=Path("/config"),
    )


def test_the_agent_has_no_tools_of_its_own_and_reads_no_settings() -> None:
    options = _options()
    assert options.tools == options.setting_sources == options.skills == []
    assert options.permission_mode == "dontAsk"
    assert options.strict_mcp_config
    assert options.verbatim_prompts
    assert options.fallback_model is None
    assert options.disallowed_tools == list(HIDDEN_TOOLS)
    assert not set(options.allowed_tools) & set(HIDDEN_TOOLS)
    assert "mcp__loanbook__decide_change_set" in HIDDEN_TOOLS


def test_all_four_sign_in_variables_are_always_set() -> None:
    env = _options().env
    assert {name: env[name] for name in SIGN_IN} == {
        "ANTHROPIC_API_KEY": "sk-ant-FAKEFAKEFAKE",
        "ANTHROPIC_AUTH_TOKEN": "",
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:1",
        "CLAUDE_CODE_OAUTH_TOKEN": "",
    }


def test_a_name_cant_name_another_variable() -> None:
    """The CLI fills in ``${NAME}`` in a header, so a person's name must never hold one."""
    options = _options("${ANTHROPIC_API_KEY}")
    assert isinstance(options.mcp_servers, dict)
    assert "ANTHROPIC" not in json.dumps(options.mcp_servers)
    assert "$" not in options.env["DESK_HEADER_X_DESK_DEV_USER"]
