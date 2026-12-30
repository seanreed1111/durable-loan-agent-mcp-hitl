"""`desk serve api` and `desk worker` as programs of their own, stopped the way Docker does it."""

import asyncio
import os
import signal
import subprocess
import sys
import time
from collections.abc import Generator
from pathlib import Path

import httpx2
import pytest
from pydantic import SecretStr

from loan_desk.cli import main
from loan_desk.settings import Settings
from tests.support import ALICE, ROOT, free_port
from tests.support.browser import Browser
from tests.support.desk_sign_in import headers_of, sign_in_at_the_desk
from tests.support.fake_keycloak import FakeKeycloak

pytestmark = pytest.mark.integration


class Programs:
    """Each runs in a folder that looks like the repo and has its own .env."""

    def __init__(self, folder: Path, settings: Settings) -> None:
        self.folder = folder
        self.settings = settings
        self.running: dict[str, subprocess.Popen[str]] = {}

    def start(self, command: str) -> str:
        """Start one, and give the first line that it prints."""
        program = subprocess.Popen(
            [sys.executable, "-m", "loan_desk.cli", *command.split()],
            cwd=self.folder,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,  # a group of its own, as in a terminal
        )
        self.running[command] = program
        assert program.stdout is not None
        return program.stdout.readline()

    def sign_in(self) -> httpx2.Client:
        """Alice goes through the pages, and then uses the API with what they gave her."""
        headers = asyncio.run(_sign_in(self.settings))
        return httpx2.Client(
            base_url=f"http://127.0.0.1:{self.settings.api_port}", trust_env=False, headers=headers
        )

    def stop(
        self, command: str, sent: signal.Signals, *, whole_group: bool = False
    ) -> tuple[int, str, str]:
        program = self.running.pop(command)
        if whole_group:
            os.killpg(program.pid, sent)
        else:
            program.send_signal(sent)
        out, err = program.communicate(timeout=30)
        return program.returncode, out, err


@pytest.fixture
def programs(
    settings: Settings, keycloak: FakeKeycloak, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[Programs]:
    settings = settings.model_copy(update={"api_port": free_port()})
    (tmp_path / "loans").symlink_to(ROOT / "loans")
    example = (ROOT / ".env.example").read_text()
    (tmp_path / ".env").write_text(
        f"{example}\n"
        f"DESK_DB_HOST={settings.db_host}\n"
        f"DESK_DB_PORT={settings.db_port}\n"
        f"DESK_DB_NAME={settings.db_name}\n"
        f"DESK_KEYCLOAK_PORT={keycloak.port}\n"
        f"DESK_API_PORT={settings.api_port}\n"
        f"DESK_AGENT_FOLDER={tmp_path}/agent\n"
    )
    monkeypatch.chdir(tmp_path)
    assert main(["loan", "seed", "loans/tiny-loan.toml"]) == 0
    started = Programs(tmp_path, settings)
    yield started
    for program in started.running.values():
        program.kill()
        program.communicate()


async def _sign_in(settings: Settings) -> dict[str, str]:
    async with Browser.for_desk(settings) as browser:
        await sign_in_at_the_desk(browser, settings, "alice", password=SecretStr("FAKEFAKEFAKE"))
        return headers_of(browser)


def _address(line: str) -> str:
    assert line.startswith("Listening on http://127.0.0.1:")
    return line.split()[2].rstrip(",")


def test_a_job_through_the_programs(programs: Programs) -> None:
    urls = {
        name: _address(programs.start(f"serve {name} --port 0")) for name in ("filings", "loanbook")
    }
    with (programs.folder / ".env").open("a") as env_file:
        env_file.write(
            f"DESK_FILINGS_URL={urls['filings']}\nDESK_LOANBOOK_URL={urls['loanbook']}\n"
        )
    api = _address(programs.start("serve api"))
    assert api == f"http://127.0.0.1:{programs.settings.api_port}"
    assert programs.start("worker") == "Waiting for jobs. Ctrl-C stops the worker.\n"

    with programs.sign_in() as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        started = client.post(
            "/jobs", json={"loan_id": "tiny-loan"}, headers={"Idempotency-Key": "a key"}
        )
        assert started.status_code == 202
        job = started.headers["Location"]
        deadline = time.monotonic() + 40
        while (now := client.get(job).json())["state"] in ("queued", "running"):
            assert time.monotonic() < deadline
            time.sleep(0.1)
        assert (now["state"], now["waiting_for"]) == ("waiting_for_person", ["approval"])

        code, _, _ = programs.stop("serve filings --port 0", signal.SIGTERM)
        assert code == 0
        down = client.post("/jobs", json={"loan_id": "tiny-loan"}, headers={"Idempotency-Key": "b"})
        assert down.status_code == 503
        assert "doesn't answer" in down.json()["detail"]

    code, log, _ = programs.stop("worker", signal.SIGTERM)
    assert (code, log.splitlines()[-1]) == (0, "Stopped.")
    assert "job_started" in log
    assert "waiting_for_person" in log
    assert "FAKEFAKEFAKE" not in log
    code, log, errors = programs.stop("serve api", signal.SIGINT)
    assert (code, log.splitlines()[-1]) == (0, "Stopped.")
    assert "Traceback" not in log + errors


@pytest.mark.parametrize("sent", [signal.SIGINT, signal.SIGHUP])
def test_ctrl_c_or_a_closed_terminal_stops_the_agent_and_keeps_the_job(
    programs: Programs, sent: signal.Signals
) -> None:
    """A terminal sends these to every program in its group."""
    urls = {
        name: _address(programs.start(f"serve {name} --port 0")) for name in ("filings", "loanbook")
    }
    with (programs.folder / ".env").open("a") as env_file:
        env_file.write(
            f"DESK_FILINGS_URL={urls['filings']}\nDESK_LOANBOOK_URL={urls['loanbook']}\n"
        )
    api = _address(programs.start("serve api"))
    assert api == f"http://127.0.0.1:{programs.settings.api_port}"
    programs.start("worker")
    with programs.sign_in() as client:
        job = client.post(
            "/jobs", json={"loan_id": "tiny-loan"}, headers={"Idempotency-Key": "a key"}
        ).headers["Location"]
        deadline = time.monotonic() + 30
        while not client.get(job).json()["filings"]:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        code, log, _ = programs.stop("worker", sent, whole_group=True)
        assert (code, log.splitlines()[-1]) == (0, "Stopped.")
        assert client.get(job).json()["state"] in ("waiting_for_person", "queued")
    # Claude Code has the program's folder in its arguments.
    assert str(programs.folder) not in subprocess.check_output(["ps", "-eo", "args"], text=True)


@pytest.mark.parametrize(
    "name",
    [
        "DESK_AGENT_CLIENT_SECRET",
        "DESK_WEB_CLIENT_SECRET",
        "DESK_AGENT_TOKENS_KEY",
        "DESK_WEB_TOKENS_KEY",
    ],
)
def test_the_api_says_which_secret_it_lacks(
    programs: Programs, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    env = programs.folder / ".env"
    env.write_text(env.read_text().replace(name, "UNUSED"))
    assert main(["serve", "api"]) == 1
    assert f"{name} is not set. Copy the line from .env.example" in capsys.readouterr().err


def test_the_api_only_runs_at_the_port_that_keycloak_knows(
    programs: Programs, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["serve", "api", "--port", str(free_port())]) == 1
    assert "Put DESK_API_PORT=" in capsys.readouterr().err


def test_in_a_container_a_server_answers_to_its_own_name_only(
    programs: Programs, keycloak: FakeKeycloak
) -> None:
    line = programs.start("serve filings --port 0 --container-name filings-mcp")
    assert "for its Compose network only" in line
    port = line.split()[2].rstrip(",").rpartition(":")[2].removesuffix("/mcp")
    url = f"http://127.0.0.1:{port}/mcp"
    person = {"Authorization": f"Bearer {keycloak.token_for(ALICE, 'filings')}"}
    with httpx2.Client(trust_env=False) as client:
        for host, status in (
            ("filings-mcp", 200),
            ("filings.localhost", 200),
            ("loanbook.localhost", 421),
            ("evil.example", 421),
        ):
            answer = client.post(
                url,
                headers={
                    **person,
                    "Host": f"{host}:{port}",
                    "Accept": "application/json, text/event-stream",
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert answer.status_code == status, answer.text
