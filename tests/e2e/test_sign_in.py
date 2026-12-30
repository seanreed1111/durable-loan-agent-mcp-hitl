"""What each container of the running Compose stack can get at.

``test_start_poll_cancel.py`` says how to start the stack."""

import json

import httpx2
import pytest

from loan_desk.settings import Settings
from tests.e2e.stack import run, start
from tests.support.keycloak_sign_in import main

pytestmark = pytest.mark.compose

COMPOSE = ("docker", "compose")

# Runs inside a container, on the network that the servers are on.
KNOCK = """
import json, sys, urllib.error, urllib.request
said = {}
for url in sys.argv[1:]:
    question = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    request = urllib.request.Request(url, json.dumps(question).encode(), {
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
        "X-Desk-Dev-User": "Alice"})
    try:
        said[url] = urllib.request.urlopen(request, timeout=10).status
    except urllib.error.HTTPError as error:
        said[url] = error.code
print(json.dumps(said))
"""


def test_the_servers_answer_nobody_without_a_token() -> None:
    urls = ("http://filings-mcp:8101/mcp", "http://loanbook-mcp:8102/mcp")
    said = run(*COMPOSE, "exec", "-T", "api", "python", "-c", KNOCK, *urls)
    assert json.loads(said) == dict.fromkeys(urls, 401)


@pytest.mark.parametrize("service", ["api", "worker"])
def test_the_agents_side_has_nothing_that_belongs_to_an_approver(service: str) -> None:
    secret = Settings().client_secret("desk-web").get_secret_value()
    variables = run(*COMPOSE, "exec", "-T", service, "env")
    assert "DESK_AGENT_CLIENT_SECRET=" in variables
    assert "DESK_WEB_CLIENT_SECRET" not in variables
    assert "DESK_DEMO_PASSWORD" not in variables
    assert secret not in variables
    kept = run(*COMPOSE, "exec", "-T", service, "ls", "-R", "/run/desk-sign-in")
    assert "alice.json" in kept
    assert "desk-web" not in kept
    assert "bob.json" not in kept


def test_a_job_needs_the_sign_in_of_the_person_it_is_for(client: httpx2.Client) -> None:
    file = Settings().sign_in_folder / "desk-agent" / "alice.json"
    file.unlink()
    try:
        refused = start(client)
        assert refused.status_code == 503
        assert "Alice isn't signed in for desk-agent. Sign in again: uv run" in refused.text
    finally:
        assert main(["alice:desk-agent"]) == 0
