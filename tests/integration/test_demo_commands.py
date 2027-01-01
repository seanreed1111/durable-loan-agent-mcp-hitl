"""The whole demo through the real `desk` command, answers typed on standard input."""

import asyncio
import io
import re
import signal
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from loan_desk.cli import main
from loan_desk.settings import Settings
from tests.support import ROOT
from tests.support.fake_keycloak import FakeKeycloak
from tests.support.sign_ins import let_agent_work_for, let_in

pytestmark = pytest.mark.integration

APPROVE_ALL = "a\na\na\ny\n" + "a\na\ny\n" + "a\na\na\n2026-08-15\ny\n"


class Shell:
    """Runs `desk` in a folder that looks like the repo and has its own .env."""

    def __init__(
        self, folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self.folder = folder
        self._monkeypatch = monkeypatch
        self._capsys = capsys

    def __call__(self, command: str, typed: str = "") -> tuple[int, str]:
        self._monkeypatch.setattr("sys.stdin", io.StringIO(typed))
        code = main(command.split())
        shown = self._capsys.readouterr()
        return code, shown.out + shown.err


@pytest.fixture
def shell(
    settings: Settings,
    keycloak: FakeKeycloak,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Shell:
    asyncio.run(let_agent_work_for(settings, "alice"))
    asyncio.run(let_in(settings, "dana"))
    (tmp_path / "loans").symlink_to(ROOT / "loans")
    (tmp_path / ".env").write_text(
        f"DESK_DB_HOST={settings.db_host}\n"
        f"DESK_DB_PORT={settings.db_port}\n"
        f"DESK_DB_NAME={settings.db_name}\n"
        "DESK_OWNER_DB_PASSWORD=owner-FAKEFAKEFAKE\n"
        "DESK_LOANBOOK_DB_PASSWORD=loanbook-FAKEFAKEFAKE\n"
        "DESK_FILINGS_DB_PASSWORD=filings-FAKEFAKEFAKE\n"
        "DESK_API_DB_PASSWORD=api-FAKEFAKEFAKE\n"
        "DESK_WORKER_DB_PASSWORD=worker-FAKEFAKEFAKE\n"
        f"DESK_KEYCLOAK_PORT={keycloak.port}\n"
        "DESK_AGENT_CLIENT_SECRET=agent-FAKEFAKEFAKE\n"
        "DESK_WEB_CLIENT_SECRET=web-FAKEFAKEFAKE\n"
        "DESK_AGENT_TOKENS_KEY=agent-tokens-key-FAKEFAKEFAKE-for-tests\n"
        "DESK_WEB_TOKENS_KEY=web-tokens-key-FAKEFAKEFAKE-for-tests\n"
        f"DESK_AGENT_FOLDER={tmp_path}/agent\n"
    )
    monkeypatch.chdir(tmp_path)
    return Shell(tmp_path, monkeypatch, capsys)


@pytest.fixture
def seeded(shell: Shell) -> Shell:
    added = "Added tiny-loan.\nFilings added: 3.\n"
    assert shell("loan seed loans/tiny-loan.toml") == (0, added)
    return shell


def test_the_whole_demo(seeded: Shell) -> None:
    code, shown = seeded("demo run")
    assert code == 0
    assert "3 proposed changes, waiting for a person" in shown
    assert "No approved terms" in seeded("loan terms")[1]

    code, shown = seeded("demo review --as Dana", APPROVE_ALL)
    assert code == 0
    assert "Reviewing as Dana, who has signed in." in shown
    assert "Done: 3 filings decided." in shown
    assert "3 approved, 0 rejected. Minimum liquidity changes on 2026-08-15." in shown
    new = shown.split("Maturity date, Incremental Term Loan")[1].split("Old value")[0]
    assert "New facility  \N{LEFT DOUBLE QUOTATION MARK}the Lender will make a further" in new

    code, shown = seeded("loan terms --as-of 2026-12-28")
    assert code == 0
    maturity = shown.split("Maturity date, Initial Term Loan")[1].split("\n\n")[0]
    assert "2029-06-30" in maturity
    assert "by Dana, " in maturity
    assert maturity.count(" EST") == 1
    assert "amendment-2, section 1" in maturity
    quote = 'From June 1, 2026, "Maturity Date" means, for the Initial Term Loan, June 30, 2029.'
    assert quote in " ".join(maturity.split())
    assert "typed name" not in shown

    before = seeded("loan terms --as-of 2025-06-01")[1]
    assert "2025-03-14 to 2026-05-31" in before
    assert "2029-06-30" not in before


def test_running_everything_twice_changes_nothing(seeded: Shell) -> None:
    assert seeded("loan seed loans/tiny-loan.toml")[1].endswith("Nothing changed.\n")
    first = seeded("demo run")
    assert seeded("demo run") == first
    seeded("demo review --as Dana", APPROVE_ALL)
    terms = seeded("loan terms")
    assert "already decided" in seeded("demo run")[1]
    assert "Nothing is waiting" in seeded("demo review --as Dana")[1]
    assert seeded("loan terms") == terms


def test_the_person_who_started_the_job_cant_review_it(
    seeded: Shell, settings: Settings, keycloak: FakeKeycloak
) -> None:
    seeded("demo run")
    code, shown = seeded("demo review --as alice", APPROVE_ALL)
    assert code == 1
    # The agent may work for her, but she isn't signed in to decide.
    assert "alice isn't signed in. Sign in as alice at http://desk.localhost:8000" in shown
    asyncio.run(let_in(settings, "alice"))
    code, shown = seeded("demo review --as alice", APPROVE_ALL)
    assert code == 1
    assert "Alice can't have loanbook:approve: that needs the role approver" in shown

    subject, name, roles = keycloak.people["alice"]
    keycloak.people["alice"] = (subject, name, roles | {"approver"})
    asyncio.run(let_in(settings, "alice"))
    code, shown = seeded("demo review --as ALICE", APPROVE_ALL)
    assert code == 1
    assert "refused (self_approval)" in shown
    with (seeded.folder / ".env").open("a") as env_file:
        env_file.write("DESK_ALLOWS_SELF_APPROVAL=true\n")
    assert seeded("demo review --as ALICE", APPROVE_ALL)[0] == 0


def test_a_rejected_line_goes_back_to_the_agent(seeded: Shell) -> None:
    """The scripted agent makes this mistake on purpose: it reads 5,000,000 as 50,000,000."""
    seeded("demo run")
    code, shown = seeded("demo review --as Dana", "a\na\nr\n\nA zero too many.\ny\n")
    assert code == 0
    assert "New value     USD 50,000,000" in shown
    assert "A rejection needs a reason." in shown
    assert "2 approved, 1 rejected." in shown
    assert "Done: 1 filing decided." in shown
    assert "credit-agreement goes back to the agent, for what you rejected." in shown
    assert "amendment-1 waits until credit-agreement is settled." in shown
    assert "amendment-2 goes back to the agent, because what it builds on has changed." in shown
    assert "a decision that you could make now" in seeded("demo review --as Dana")[1]

    assert "1 proposed change, waiting for a person" in seeded("demo run")[1]
    code, shown = seeded("demo review --as Dana", "a\ny\n" + "a\na\ny\n" + "a\na\nn\ny\n")
    assert code == 0
    assert "New value     USD 5,000,000" in shown
    assert "never because its conditions won't be met" in shown
    assert "Done: 3 filings decided." in shown
    assert "USD 5,000,000" in seeded("loan terms --as-of 2026-12-28")[1]


def test_a_date_that_is_too_early_is_asked_for_again(seeded: Shell) -> None:
    seeded("demo run")
    second = "a\na\na\n{}\ny\n"
    typed = "a\na\na\ny\n" + "a\na\ny\n" + second.format("soon\n2020-01-01")
    code, shown = seeded("demo review --as Dana", typed + second.format("2026-08-15"))
    assert code == 0
    assert "Write the date like" in shown
    assert "Refused: Minimum liquidity (Whole loan) can't change on 2020-01-01" in shown


def test_stopping_halfway_keeps_what_was_recorded(seeded: Shell) -> None:
    seeded("demo run")
    code, shown = seeded("demo review --as Dana", "a\na\na\ny\na\nq\n")
    assert code == 0
    assert "Stopped." in shown
    code, shown = seeded("demo review --as Dana", "a\na\nn\na\n")  # the input ends here
    assert code == 1
    assert "Not recorded." in shown
    assert "2 filings waiting" in shown
    assert "2027-01-16" in seeded("loan terms --as-of 2026-12-28")[1]


def test_what_is_missing_is_explained(shell: Shell) -> None:
    assert "adds a loan" in shell("demo run")[1]
    assert "desk loan seed loans/tiny-loan.toml" in shell("demo run")[1]
    assert "adds one" in shell("loan terms")[1]
    env = (shell.folder / ".env").read_text()
    for change, command, expected in (
        (("DESK_AGENT_CLIENT_SECRET", "UNUSED"), "demo run", "DESK_AGENT_CLIENT_SECRET is not set"),
        (("DESK_WEB_CLIENT_SECRET", "UNUSED"), "demo review --as Dana", "DESK_WEB_CLIENT_SECRET"),
        (("DESK_AGENT_TOKENS_KEY", "UNUSED"), "demo run", "DESK_AGENT_TOKENS_KEY is not set"),
        (("DESK_WEB_TOKENS_KEY", "UNUSED"), "demo review --as Dana", "DESK_WEB_TOKENS_KEY"),
        (("agent-tokens", "other-tokens"), "demo run", "Alice isn't signed in for desk-agent."),
        (("web-tokens", "other-tokens"), "demo review --as Dana", "Dana isn't signed in for"),
        (("DESK_KEYCLOAK_PORT=", "DESK_KEYCLOAK_PORT=9 #"), "demo run", "Alice has ended"),
    ):
        (shell.folder / ".env").write_text(env.replace(*change))
        code, shown = shell(command)
        assert code == 1
        assert expected in shown
        assert "FAKEFAKEFAKE" not in shown
    for change, expected in (
        (("loanbook-FAKE", "wrong-FAKE"), "can't sign in to Postgres"),
        (("DESK_LOANBOOK_DB_PASSWORD", "UNUSED"), "DESK_LOANBOOK_DB_PASSWORD is not set"),
        (("DESK_DB_NAME=desk_test", "DESK_DB_NAME=postgres #"), "tables are missing or"),
    ):
        (shell.folder / ".env").write_text(env.replace(*change))
        for command in ("loan terms", "demo review --as Dana"):
            code, shown = shell(command)
            assert code == 1
            assert expected in shown
        assert "FAKEFAKEFAKE" not in shown
    assert "loans is a folder" in shell("loan seed loans")[1]
    (shell.folder / "loans").unlink()
    assert "top folder of the repo" in shell("demo run")[1]


def test_a_server_runs_until_ctrl_c(seeded: Shell) -> None:
    server = subprocess.Popen(
        [sys.executable, "-m", "loan_desk.cli", "serve", "filings", "--port", "0"],
        cwd=seeded.folder,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert server.stdout is not None
        assert re.match(r"Listening on http://127\.0\.0\.1:\d+/mcp, ", server.stdout.readline())
        server.send_signal(signal.SIGINT)
        assert server.communicate(timeout=10) == ("Stopped.\n", "")
        assert server.returncode == 0
    finally:
        server.kill()

    with socket.create_server(("127.0.0.1", 0)) as taken:
        code, shown = seeded(f"serve loanbook --port {taken.getsockname()[1]}")
    assert (code, "another program uses that port" in shown) == (1, True)


# --- desk audit -------------------------------------------------------------------------


def test_one_command_traces_a_term_back_to_its_quote_its_proposal_and_its_approver(
    seeded: Shell,
) -> None:
    seeded("demo run")
    assert seeded("demo review --as Dana", APPROVE_ALL)[0] == 0
    terms = seeded("loan terms --as-of 2026-12-28")[1]
    maturity = terms.split("Maturity date, Initial Term Loan")[1].split("\n\n")[0]
    (trace,) = re.findall(r"Trace +desk (audit show --term-version \d+)", maturity)
    code, shown = seeded(trace)
    assert code == 0
    said = " ".join(shown.split())
    quote = 'From June 1, 2026, "Maturity Date" means, for the Initial Term Loan, June 30, 2029.'
    for part in (
        "Maturity date, Initial Term Loan Value 2029-06-30 In force from 2026-06-01",
        "Filing amendment-2 (Second Amendment) Section 1 Quote",
        quote,
        "Person Alice, whose job the agent worked on Job ",
        "Sent in Alice through desk-agent, ",
        "Person Dana, 20",
        "Logged Dana through desk-web, ",
    ):
        assert part in said, part
    assert shown.count(" EST (row ") == 2

    (job,) = re.findall(r"Job +(\S+)", shown)
    code, shown = seeded(f"audit show --job {job}")
    assert code == 0
    for tool in (
        *("filings.read_section", "loanbook.propose_changes"),  # by the agent
        *("filings.list_filings", "loanbook.get_change_sets"),  # by the worker
    ):
        assert f"{tool}: ok" in shown, tool
    assert shown.count("loanbook.decide_change_set: ok") == 3
    assert "Tool call     toolu_" in shown

    code, shown = seeded("audit verify")
    assert code == 0
    (last,) = re.findall("Last hash: ([0-9a-f]{64})", shown)
    assert seeded(f"audit verify --expect-last-hash {last}")[0] == 0
    code, shown = seeded(f"audit verify --expect-last-hash {'a' * 64}")
    assert code == 1
    assert "desk: the hash aaa" in shown


@pytest.mark.parametrize(
    ("command", "said"),
    [
        ("audit show --term-version 99", "There is no term version 99"),
        (
            "audit show --job 00000000-0000-0000-0000-000000000001",
            "The audit log has no call for job",
        ),
    ],
)
def test_what_isnt_in_the_log_is_said(seeded: Shell, command: str, said: str) -> None:
    code, shown = seeded(command)
    assert (code, said in shown) == (1, True), shown


@pytest.mark.parametrize(
    "command",
    [
        "audit show",
        "audit show --term-version x",
        "audit show --job x",
        "audit show --term-version 1 --job 00000000-0000-0000-0000-000000000001",
        "audit verify --expect-last-hash abc",
    ],
)
def test_a_wrong_audit_command_is_explained(shell: Shell, command: str) -> None:
    with pytest.raises(SystemExit, match="2"):
        shell(command)
