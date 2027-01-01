import json
import subprocess
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest
from claude_agent_sdk import ClaudeAgentOptions, InMemorySessionStore
from claude_agent_sdk.types import HookContext, HookInput

from loan_desk.agent import launcher
from loan_desk.agent.launcher import BUNDLED_CLI, write_launcher
from loan_desk.agent.options import HIDDEN_TOOLS, ModelConnection, ServerUrls, agent_options
from loan_desk.ports import Checkpoint, JobRun, Session
from tests.support import ALICE, AnythingGoes
from tests.support.tokens import tokens_of

SIGN_IN = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_OAUTH_TOKEN",
)


def _options(folder: Path, checkpoint: Checkpoint | None = None) -> ClaudeAgentOptions:
    return agent_options(
        ModelConnection(base_url="http://127.0.0.1:1", api_key="sk-ant-FAKEFAKEFAKE"),
        ServerUrls(filings="http://127.0.0.1:2/mcp", loan_book="http://127.0.0.1:3/mcp"),
        JobRun(ALICE, UUID(int=1), "tiny-loan", epoch=3),
        tokens_of(ALICE),
        checkpoint or AnythingGoes(),
        session=Session(UUID(int=2), is_resumed=False),
        transcripts=InMemorySessionStore(),
        working_folder=Path("/work"),
        config_folder=folder,
        compact_window=100_000,
    )


async def _gate(folder: Path, checkpoint: Checkpoint) -> Any:
    (gate,) = (_options(folder, checkpoint).hooks or {})["PreToolUse"]
    (refuse,) = gate.hooks
    call = {"hook_event_name": "PreToolUse", "tool_input": {"document_id": "amendment-1"}}
    return await refuse(cast(HookInput, call), None, HookContext(signal=None))


async def test_a_write_goes_through_unless_it_cant_be_checked(tmp_path: Path) -> None:
    """Claude Code goes on with a call when the program it asked about it fails."""

    class Broken(AnythingGoes):
        async def why_not_propose(self, document_id: str) -> str | None:
            raise ConnectionError("The database is away.")

    assert await _gate(tmp_path, AnythingGoes()) == {}
    answer = (await _gate(tmp_path, Broken()))["hookSpecificOutput"]
    assert answer["permissionDecision"] == "deny"
    assert "Try again" in answer["permissionDecisionReason"]


def test_the_agent_has_no_tools_of_its_own_and_reads_no_settings(tmp_path: Path) -> None:
    options = _options(tmp_path)
    assert options.tools == options.setting_sources == options.skills == []
    assert options.permission_mode == "dontAsk"
    assert options.strict_mcp_config
    assert options.verbatim_prompts
    assert options.fallback_model is None
    assert options.max_budget_usd is None
    assert options.disallowed_tools == list(HIDDEN_TOOLS)
    assert not set(options.allowed_tools) & set(HIDDEN_TOOLS)
    assert "mcp__loanbook__decide_change_set" in HIDDEN_TOOLS


def test_all_four_sign_in_variables_are_always_set(tmp_path: Path) -> None:
    env = _options(tmp_path).env
    assert {name: env[name] for name in SIGN_IN} == {
        "ANTHROPIC_API_KEY": "sk-ant-FAKEFAKEFAKE",
        "ANTHROPIC_AUTH_TOKEN": "",
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:1",
        "CLAUDE_CODE_OAUTH_TOKEN": "",
    }


def test_each_server_gets_its_own_token_and_none_is_written_out(tmp_path: Path) -> None:
    options = _options(tmp_path)
    assert isinstance(options.mcp_servers, dict)
    values = set()
    for name in ("filings", "loanbook"):
        config = json.dumps(options.mcp_servers[name])
        variable = f"DESK_{name.upper()}_HEADER_AUTHORIZATION"
        assert f'"Authorization": "${{{variable}}}"' in config
        assert options.env[variable].startswith("Bearer ey")
        assert "ey" not in config
        values.add(options.env[variable])
    assert len(values) == 2


def test_the_five_minute_cache_is_asked_for_and_every_tool_is_listed(tmp_path: Path) -> None:
    env = _options(tmp_path).env
    assert env["FORCE_PROMPT_CACHING_5M"] == "1"
    assert env["ENABLE_TOOL_SEARCH"] == "false"


def test_a_conversation_is_as_long_as_the_setting_says(tmp_path: Path) -> None:
    env = _options(tmp_path).env
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "100000"
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"


def test_the_launcher_passes_on_what_it_knows_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert BUNDLED_CLI.is_file()
    fake_cli = tmp_path / "it's a program"
    fake_cli.write_text('#!/bin/sh\nenv\necho "arguments: $#, $2"\n')
    fake_cli.chmod(0o700)
    monkeypatch.setattr(launcher, "BUNDLED_CLI", fake_cli)
    shell = {
        "PATH": "/usr/bin:/bin",
        "OURS": "two\nlines=kept",
        "CLAUDE_CODE_USE_SOMETHING_NEW": "1",
        "lower_case": "x",
        "MULTI": "a\nOURS=forged",
        "IFS": "S",
    }
    odd = {name.encode(): value.encode() for name, value in shell.items()}
    odd |= {b"LANG": b"C.UTF-8", b"BYTES": b"caf\xe9 x"}  # not UTF-8
    done = subprocess.run(
        [write_launcher(tmp_path, ["OURS"]), "--flag", "a  b"],
        env=odd,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "OURS=two\nlines=kept\n" in done.stdout
    assert "arguments: 2, a  b" in done.stdout
    for gone in ("SOMETHING_NEW", "lower_case", "MULTI", "forged", "IFS", "BYTES"):
        assert gone not in done.stdout
