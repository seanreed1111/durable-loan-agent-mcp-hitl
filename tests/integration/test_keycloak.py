"""The real Keycloak, started from the realm file that Compose uses.

What the servers make of a token is tested in ``test_access.py``, with tokens from a stand-in. This
checks that Keycloak gives the tokens that the stand-in says it does, and that the servers take
them. It also checks the login page, which the stand-in doesn't have.
"""

import socket
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

import httpx2
import jwt
import pytest
from pydantic import SecretStr
from testcontainers.core.container import DockerContainer

from loan_desk.agent.options import ServerUrls
from loan_desk.auth.file_token_source import saved_sign_ins
from loan_desk.auth.scopes import CLIENT_SCOPES, RESOURCES, ClientId, Scope, ServerName
from loan_desk.auth.verifier import KeycloakVerifier, SigningKeys
from loan_desk.clock import SystemClock
from loan_desk.mcp_servers.serving import serve_filings, serve_loan_book
from loan_desk.ports import SignInNeeded
from loan_desk.settings import Settings
from tests.contracts import check_token_source
from tests.integration.conftest import Desk
from tests.integration.test_access import (
    EVERY_SCOPE,
    check_what_a_token_reaches,
    question,
    tools_with,
)
from tests.support import ROOT
from tests.support.keycloak_sign_in import SignInFailed, main, save, sign_in

pytestmark = pytest.mark.integration

IMAGE = "keycloak/keycloak:26.8.4"  # the same as compose.yaml
PASSWORD = "demo-FAKEFAKEFAKE"
# The plan's table: who can have what, and through which program.
CAN_HAVE: dict[tuple[str, ClientId], set[Scope]] = {
    ("alice", "desk-agent"): {"filings:read", "loanbook:read", "loanbook:propose"},
    ("alice", "desk-web"): {"filings:read", "loanbook:read"},
    ("bob", "desk-agent"): {"filings:read", "loanbook:read"},
    ("bob", "desk-web"): {"filings:read", "loanbook:read", "loanbook:approve"},
}
EVERYBODY = pytest.mark.parametrize(("person", "client_id"), CAN_HAVE)


@pytest.fixture(scope="module")
def running() -> Generator[Settings]:
    """Keycloak, on a free port. The port is part of its name, so it has to be known before."""
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    settings = Settings.model_validate(
        {
            "keycloak_port": port,
            "agent_client_secret": "agent-FAKEFAKEFAKE",
            "web_client_secret": "web-FAKEFAKEFAKE",
            "demo_password": PASSWORD,
        }
    )
    container = (
        DockerContainer(IMAGE)
        .with_command("start-dev --import-realm")
        .with_volume_mapping(
            str(ROOT / "deploy" / "keycloak"), "/opt/keycloak/data/import", mode="ro"
        )
        .with_env("KC_HOSTNAME", settings.sign_in_issuer.removesuffix("/realms/desk"))
        .with_env("DESK_AGENT_CLIENT_SECRET", "agent-FAKEFAKEFAKE")
        .with_env("DESK_WEB_CLIENT_SECRET", "web-FAKEFAKEFAKE")
        .with_env("DESK_DEMO_PASSWORD", PASSWORD)
        .with_bind_ports(8080, port)
    )
    with container:
        deadline = time.monotonic() + 180  # it needs about 15 seconds, and more when it's cold
        while not _is_up(settings):
            assert time.monotonic() < deadline, container.get_logs()
            time.sleep(0.5)
        yield settings


def _is_up(settings: Settings) -> bool:
    try:
        return httpx2.get(settings.keycloak_url, trust_env=False, timeout=5).status_code == 200
    except httpx2.TransportError:
        return False


@pytest.fixture
def signed_in(running: Settings, tmp_path: Path) -> Settings:
    """Everybody through every program, in a folder of this test."""
    settings = running.model_copy(update={"sign_in_folder": tmp_path / "sign-in"})
    for person, client_id in CAN_HAVE:
        answer = sign_in(settings, person, client_id)
        save(settings.sign_in_folder, person, client_id, answer["refresh_token"])
    return settings


def claims_of(token: str) -> dict[str, Any]:
    return jwt.decode(token, options={"verify_signature": False})


def refresh(settings: Settings, client_id: ClientId, token: str, scope: str) -> dict[str, Any]:
    return httpx2.post(
        f"{settings.keycloak_url}/protocol/openid-connect/token",
        auth=(client_id, settings.client_secret(client_id).get_secret_value()),
        data={"grant_type": "refresh_token", "refresh_token": token, "scope": scope},
        trust_env=False,
    ).json()


# --- What Keycloak gives ----------------------------------------------------------------


@EVERYBODY
def test_each_person_gets_only_what_their_role_and_the_program_allow(
    running: Settings, person: str, client_id: ClientId
) -> None:
    """Each scope is asked for alone, at the login page and again with the refresh token."""
    whole = sign_in(running, person, client_id)
    assert set(whole["scope"].split()) == CAN_HAVE[person, client_id]
    for scope in EVERY_SCOPE:
        if scope not in CLIENT_SCOPES[client_id]:  # for nobody, whatever their role
            with pytest.raises(SignInFailed, match="invalid_scope"):
                sign_in(running, person, client_id, scopes=frozenset({scope}))
            refused = refresh(running, client_id, whole["refresh_token"], scope)
            assert refused["error"] == "invalid_scope"
            continue
        granted = {scope} & CAN_HAVE[person, client_id]
        for answer in (
            sign_in(running, person, client_id, scopes=frozenset({scope})),
            refresh(running, client_id, whole["refresh_token"], scope),
        ):
            claims = claims_of(answer["access_token"])
            assert set(claims["scope"].split()) == granted
            assert claims["azp"] == client_id
            assert claims["preferred_username"] == person
            assert claims.get("aud") == (
                RESOURCES["filings" if scope == "filings:read" else "loanbook"] if granted else None
            )
            assert claims["exp"] - claims["iat"] == 30 * 60


@EVERYBODY
async def test_the_servers_let_each_token_do_what_the_plan_says(
    desk: Desk, signed_in: Settings, person: str, client_id: ClientId
) -> None:
    settings = desk.settings.model_copy(update={"keycloak_port": signed_in.keycloak_port})
    whole = sign_in(signed_in, person, client_id)
    async with serve_filings(settings) as filings, serve_loan_book(settings) as loan_book:
        servers = ServerUrls(filings=filings, loan_book=loan_book)
        names: tuple[ServerName, ...] = ("filings", "loanbook")
        for server in names:
            may = CAN_HAVE[person, client_id]
            here = {scope for scope in may if scope.startswith(f"{server}:")}
            token = refresh(signed_in, client_id, whole["refresh_token"], " ".join(here))
            value = token["access_token"]
            await check_what_a_token_reaches(servers, value, server, tools_with(server, may))
            for wrong, why in (
                (value, "made out to the other server"),
                (whole["access_token"], "good at both"),
                (whole["refresh_token"], "a refresh token"),
            ):
                url = {"filings": loan_book, "loanbook": filings}[server]
                async with httpx2.AsyncClient(trust_env=False) as http:
                    refused = await http.post(
                        url,
                        json=question("tools/list"),
                        headers={"Authorization": f"Bearer {wrong}"},
                    )
                assert refused.status_code == 401, why


def test_there_is_no_way_round_the_login_page(running: Settings) -> None:
    endpoint = f"{running.keycloak_url}/protocol/openid-connect"
    with httpx2.Client(trust_env=False) as http:
        for client_id, secret in (
            ("desk-agent", "agent-FAKEFAKEFAKE"),
            ("desk-web", "web-FAKEFAKEFAKE"),
        ):
            for grant in (
                {"grant_type": "password", "username": "bob", "password": PASSWORD},
                {"grant_type": "client_credentials"},
            ):
                body = {**grant, "scope": "loanbook:read"}
                refused = http.post(f"{endpoint}/token", auth=(client_id, secret), data=body)
                assert refused.json()["error"] == "unauthorized_client"
            ask = {"response_type": "code", "client_id": client_id, "scope": "loanbook:read"}
            own = {**ask, "redirect_uri": "http://desk.localhost:8000/oauth/callback"}
            without_pkce = http.get(f"{endpoint}/auth", params=own)
            assert "error=invalid_request" in without_pkce.headers["location"]
            elsewhere = http.get(
                f"{endpoint}/auth", params={**ask, "redirect_uri": "http://evil.example/oauth/x"}
            )
            assert elsewhere.status_code == 400
        # Keycloak brings a program of its own that takes a password. It gets none of our scopes.
        for scope in EVERY_SCOPE:
            body = {
                "grant_type": "password",
                "client_id": "admin-cli",
                "username": "bob",
                "password": PASSWORD,
                "scope": scope,
            }
            assert http.post(f"{endpoint}/token", data=body).json()["error"] == "invalid_scope"
        # Nobody can register a program of their own, with our scopes or without.
        for extra in ({}, {"scope": "loanbook:approve"}):
            new = {"client_name": "x", "redirect_uris": ["http://evil.example/cb"], **extra}
            address = f"{running.keycloak_url}/clients-registrations/openid-connect"
            assert http.post(address, json=new).status_code in (401, 403)


def test_a_wrong_password_or_secret_doesnt_get_in(running: Settings) -> None:
    with pytest.raises(SignInFailed, match="doesn't take this name and password"):
        sign_in(running, "alice", "desk-agent", password=SecretStr("wrong-FAKEFAKEFAKE"))
    wrong = running.model_copy(update={"agent_client_secret": running.web_client_secret})
    with pytest.raises(SignInFailed, match="gives desk-agent no token"):
        sign_in(wrong, "alice", "desk-agent")


# --- What our programs make of it -------------------------------------------------------


async def test_a_kept_sign_in_gives_a_token_for_each_server(signed_in: Settings) -> None:
    agent, web = (saved_sign_ins(signed_in, c) for c in ("desk-agent", "desk-web"))
    alice = (await agent("Alice").token("loanbook")).actor
    # This id is in the loan book, so it has to be the same in every new container.
    assert alice.subject == "a11ce000-0000-4000-8000-000000000001"
    assert (alice.name, alice.client_id) == ("alice", "desk-agent")
    await check_token_source(agent("alice"), alice)
    await check_token_source(web("bob"), (await web("bob").token("filings")).actor)
    # Two workers with the same file don't get in each other's way.
    others = [saved_sign_ins(signed_in, "desk-agent")("alice") for _ in range(3)]
    for source in (*others, *others):
        assert (await source.token("filings")).actor == alice
    with pytest.raises(SignInNeeded, match="bob can't have loanbook:propose"):
        await agent("bob").token("loanbook")
    with pytest.raises(SignInNeeded, match="alice can't have loanbook:approve"):
        await web("alice").token("loanbook")


async def test_a_sign_in_that_was_ended_at_keycloak_gives_no_more_tokens(
    signed_in: Settings,
) -> None:
    answer = sign_in(signed_in, "alice", "desk-agent")
    file = save(signed_in.sign_in_folder, "alice", "desk-agent", answer["refresh_token"])
    source = saved_sign_ins(signed_in, "desk-agent")("alice")
    await source.token("filings")
    secret = signed_in.client_secret("desk-agent").get_secret_value()
    ended = httpx2.post(
        f"{signed_in.keycloak_url}/protocol/openid-connect/logout",
        auth=("desk-agent", secret),
        data={"refresh_token": answer["refresh_token"]},
        trust_env=False,
    )
    assert ended.status_code == 204
    with pytest.raises(SignInNeeded, match="has ended"):
        await source.token("loanbook")
    assert file.exists()


async def test_the_verifier_takes_nothing_but_an_access_token(running: Settings) -> None:
    keys = SigningKeys(running.keycloak_url, SystemClock())
    answer = sign_in(running, "alice", "desk-agent", scopes=frozenset({"openid", "loanbook:read"}))
    verifier = KeycloakVerifier("loanbook", running.sign_in_issuer, keys)
    assert await verifier.verify_token(answer["access_token"]) is not None
    assert await verifier.verify_token(answer["id_token"]) is None
    assert await verifier.verify_token(answer["refresh_token"]) is None


def test_the_command_that_signs_the_demo_people_in(
    running: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    env = tmp_path / ".env"
    env.write_text(
        f"DESK_KEYCLOAK_PORT={running.keycloak_port}\n"
        "DESK_AGENT_CLIENT_SECRET=agent-FAKEFAKEFAKE\n"
        "DESK_WEB_CLIENT_SECRET=web-FAKEFAKEFAKE\n"
        f"DESK_DEMO_PASSWORD={PASSWORD}\n"
    )
    monkeypatch.chdir(tmp_path)
    assert main([]) == 0
    first, second = capsys.readouterr().out.splitlines()
    assert first.startswith("alice is signed in for desk-agent until ")
    assert second.startswith("bob is signed in for desk-web until ")
    assert first.endswith(" EST.")
    kept = sorted(p.relative_to(tmp_path) for p in tmp_path.glob(".sign-in/*/*"))
    assert [str(path) for path in kept] == [
        ".sign-in/desk-agent/alice.json",
        ".sign-in/desk-web/bob.json",
    ]
    assert main(["alice:desk-web"]) == 0
    assert "Not allowed for alice: loanbook:approve" in capsys.readouterr().out
    assert main(["--token", "loanbook", "bob:desk-web"]) == 0
    claims = claims_of(capsys.readouterr().out.strip())
    assert claims["aud"] == RESOURCES["loanbook"]
    assert set(claims["scope"].split()) == {"loanbook:approve", "loanbook:read"}
    env.write_text(env.read_text().replace(PASSWORD, "wrong-FAKEFAKEFAKE"))
    assert main(["bob:desk-web"]) == 1
    env.write_text("DESK_KEYCLOAK_PORT=9\nDESK_DEMO_PASSWORD=x-FAKEFAKEFAKE\n")
    assert main(["bob:desk-web"]) == 1
    said = capsys.readouterr().err
    assert "Not signed in: Keycloak doesn't take" in said
    assert "docker compose up --detach --wait keycloak" in said
    assert "FAKEFAKEFAKE" not in said
