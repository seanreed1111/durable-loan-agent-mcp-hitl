"""What each container of the running Compose stack can get at.

``test_start_poll_cancel.py`` says how to start the stack."""

import json

import httpx2
import pytest

from loan_desk.settings import Settings
from tests.e2e.stack import API, client_of, follow, run, start

pytestmark = pytest.mark.compose

COMPOSE = ("docker", "compose")

# Runs inside a container, on the network that the servers are on.
KNOCK = """
import json, sys, urllib.error, urllib.request
said = {}
for url in sys.argv[1:]:
    question = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    request = urllib.request.Request(url, json.dumps(question).encode(), {
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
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


def test_a_worker_has_nothing_that_belongs_to_an_approver() -> None:
    """The API has both programs' secrets, because it is where people sign in."""
    settings = Settings()
    for service in ("worker", "filings-mcp", "loanbook-mcp"):
        variables = run(*COMPOSE, "exec", "-T", service, "env")
        for name in ("DESK_WEB_CLIENT_SECRET", "DESK_WEB_TOKENS_KEY", "DESK_DEMO_PASSWORD"):
            assert name not in variables, (service, name)
        for secret in (settings.client_secret("desk-web"), settings.tokens_key("desk-web")):
            assert secret.get_secret_value() not in variables
    assert "DESK_AGENT_TOKENS_KEY=" in run(*COMPOSE, "exec", "-T", "worker", "env")
    assert "DESK_DEMO_PASSWORD" not in run(*COMPOSE, "exec", "-T", "api", "env")


def test_the_api_answers_nobody_who_isnt_signed_in(client: httpx2.Client) -> None:
    with httpx2.Client(base_url=API, trust_env=False, timeout=10) as stranger:
        assert stranger.get("/healthz").status_code == 200
        assert stranger.get("/jobs").status_code == 401
        refused = start(stranger)
        assert refused.status_code == 401
        assert "Sign in first, at http://desk.localhost:8000" in refused.text
        stranger.headers["Cookie"] = client.headers["Cookie"]
        assert start(stranger).status_code == 403  # the cookie alone changes nothing


def test_a_job_waits_while_its_person_is_away_and_then_goes_on(client: httpx2.Client) -> None:
    started = start(client)
    assert started.status_code == 202, started.text
    job = started.headers["Location"]
    signed_out = client.post("/sign-out", headers={"Host": "desk.localhost:8000"})
    assert "You are signed out." in signed_out.text
    with client_of("bob") as bob:
        follow(bob, job, "waiting_for_person")
        now = bob.get(job).json()
        assert (now["state"], now["waiting_for"]) == ("waiting_for_person", ["sign_in"])
        assert bob.post(f"{job}/resume").status_code == 403
    with client_of("alice") as again:
        events = follow(again, job, "waiting_for_person", after=now["last_event_no"])
        assert events[0]["details"] == {"reason": "signed in again"}
        now = again.get(job).json()
        assert now["waiting_for"] == ["approval"]
        assert [(f["changes"], f["attempts"]) for f in now["filings"]] == [(3, 1), (2, 1), (3, 1)]
        assert again.post(f"{job}/cancel").json()["state"] == "cancelled"
        follow(again, job, "proposals_withdrawn")
