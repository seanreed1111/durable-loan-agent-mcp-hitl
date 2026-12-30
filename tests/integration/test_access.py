"""Who may use which tool. Every tool, person, program and permission, over HTTP.

Two things have to agree for a tool to run: Keycloak gives this person the permission through this
program, and the servers' own table lets the program have it. Here a stand-in signs the tokens, so
that they can also say what the real Keycloak never would. ``test_keycloak.py`` goes through the
same matrix with tokens from the real one.
"""

import itertools
import json
from collections.abc import Iterable, Mapping
from typing import Any

import httpx2
import pytest

from loan_desk.agent.options import ServerUrls
from loan_desk.auth.scopes import (
    CLIENT_SCOPES,
    READ_SCOPE,
    RESOURCES,
    TOOL_SCOPES,
    Scope,
    ServerName,
)
from loan_desk.mcp_servers.serving import serve_filings, serve_loan_book
from tests.integration.conftest import Desk
from tests.support import ALICE, DANA
from tests.support.fake_keycloak import FakeKeycloak

pytestmark = pytest.mark.integration

EVERY_SCOPE: tuple[Scope, ...] = (
    "filings:read",
    "loanbook:read",
    "loanbook:propose",
    "loanbook:approve",
)
ACCEPT = {"Accept": "application/json, text/event-stream"}


def url_of(servers: ServerUrls, server: ServerName) -> str:
    return {"filings": servers.filings, "loanbook": servers.loan_book}[server]


def question(method: str, **params: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


async def ask(
    http: httpx2.AsyncClient, url: str, token: str, method: str, **params: Any
) -> httpx2.Response:
    """A request of an older client, which doesn't name the tool in a header."""
    headers = {**ACCEPT, "Authorization": f"Bearer {token}"}
    return await http.post(url, json=question(method, **params), headers=headers)


def answer_in(response: httpx2.Response) -> dict[str, Any]:
    """The answer, also when it comes as an event stream."""
    text = response.text
    if response.headers["content-type"].startswith("text/event-stream"):
        text = next(line for line in text.splitlines() if line.startswith("data: {"))[6:]
    return json.loads(text)["result"]


async def check_what_a_token_reaches(
    servers: ServerUrls, token: str, server: ServerName, allowed: Iterable[str]
) -> None:
    """The tools in ``allowed`` run, and no other does, whichever way it is asked for."""
    url, tools, expected = url_of(servers, server), TOOL_SCOPES[server], set(allowed)
    async with httpx2.AsyncClient(trust_env=False) as http:
        if not expected:  # the token can't even read
            for tool in tools:
                refused = await ask(http, url, token, "tools/call", name=tool, arguments={})
                assert refused.status_code == 403
            return
        listed = answer_in(await ask(http, url, token, "tools/list"))["tools"]
        assert {tool["name"] for tool in listed} == expected
        for tool, scope in tools.items():
            # No tool does anything without arguments, so one that runs only complains about that.
            result = answer_in(await ask(http, url, token, "tools/call", name=tool, arguments={}))
            said = result["content"][0]["text"]
            assert result["isError"]
            assert (f"it needs the scope {scope}" in said) is (tool not in expected), said
            # A client of today names the tool in a header too, and gets the answer of the web.
            named = await http.post(
                url,
                json=question("tools/call", name=tool, arguments={}),
                headers={
                    **ACCEPT,
                    "Authorization": f"Bearer {token}",
                    "Mcp-Method": "tools/call",
                    "Mcp-Name": tool,
                },
            )
            if tool in expected:
                assert named.status_code == 200, named.text
            else:
                assert named.status_code == 403
                challenge = named.headers["www-authenticate"]
                assert 'error="insufficient_scope"' in challenge
                assert f'scope="{scope}"' in challenge


def tools_with(server: ServerName, scopes: Iterable[str]) -> set[str]:
    """What the plan's table allows. Without the read scope, a server answers nothing."""
    have = set(scopes)
    if READ_SCOPE[server] not in have:
        return set()
    return {tool for tool, scope in TOOL_SCOPES[server].items() if scope in have}


# --- The matrix -------------------------------------------------------------------------

SCOPE_SETS = [
    frozenset(chosen) for n in range(5) for chosen in itertools.combinations(EVERY_SCOPE, n)
]


@pytest.mark.parametrize("client_id", CLIENT_SCOPES)
@pytest.mark.parametrize("server", RESOURCES)
async def test_every_tool_with_every_set_of_scopes(
    desk: Desk, servers: ServerUrls, keycloak: FakeKeycloak, server: ServerName, client_id: str
) -> None:
    """Whatever a token says, a program never gets more than its own part."""
    for scopes in SCOPE_SETS:
        token = keycloak.sign(aud=RESOURCES[server], azp=client_id, scope=" ".join(scopes))
        expected = tools_with(server, scopes & CLIENT_SCOPES[client_id])
        await check_what_a_token_reaches(servers, token, server, expected)
    assert await desk.count("loanbook.change_sets") == 0


async def test_the_agents_token_never_decides_whatever_it_says(
    servers: ServerUrls, keycloak: FakeKeycloak
) -> None:
    everything = " ".join(EVERY_SCOPE)
    token = keycloak.sign(aud=RESOURCES["loanbook"], azp="desk-agent", scope=everything)
    async with httpx2.AsyncClient(trust_env=False) as http:
        for headers in (
            {},
            {"Mcp-Method": "tools/call", "Mcp-Name": "get_terms"},  # says one thing, asks another
            {"Mcp-Method": "tools/list"},
            {"Mcp-Method": "TOOLS/CALL", "Mcp-Name": "Decide_Change_Set"},
            {"Mcp-Name": "=?base64?ZGVjaWRlX2NoYW5nZV9zZXQ=?="},
        ):
            answer = await http.post(
                servers.loan_book,
                json=question("tools/call", name="decide_change_set", arguments={}),
                headers={**ACCEPT, **headers, "Authorization": f"Bearer {token}"},
            )
            assert answer.status_code >= 400 or (
                "needs the scope loanbook:approve" in answer_in(answer)["content"][0]["text"]
            )


# --- Without a good token ---------------------------------------------------------------


def _bad_tokens(keycloak: FakeKeycloak, server: ServerName) -> Mapping[str, dict[str, str]]:
    other: ServerName = "filings" if server == "loanbook" else "loanbook"
    good = keycloak.token_for(ALICE, server)
    all_scopes = " ".join(EVERY_SCOPE)
    header, body, _ = good.split(".")
    tokens = {
        "for the other server": keycloak.token_for(ALICE, other),
        "for both servers": keycloak.sign(aud=list(RESOURCES.values()), scope=all_scopes),
        "from another realm": keycloak.sign(
            aud=RESOURCES[server], scope=all_scopes, iss="http://x"
        ),
        "expired": keycloak.sign(aud=RESOURCES[server], scope=all_scopes, exp=1),
        "unsigned": f"{header}.{body}.",
        "for another program": keycloak.sign(
            aud=RESOURCES[server], scope=all_scopes, azp="admin-cli"
        ),
    }
    return {
        "nothing": {},
        "a typed name, as before phase 6": {"X-Desk-Dev-User": "Alice"},
        "a password": {"Authorization": "Basic YWxpY2U6eA=="},
        "no token": {"Authorization": "Bearer"},
        "a token in another place": {"X-Authorization": f"Bearer {good}", "Cookie": f"t={good}"},
        **{why: {"Authorization": f"Bearer {token}"} for why, token in tokens.items()},
    }


@pytest.mark.parametrize("server", RESOURCES)
async def test_no_tool_answers_without_a_good_token(
    servers: ServerUrls, keycloak: FakeKeycloak, server: ServerName
) -> None:
    url = url_of(servers, server)
    async with httpx2.AsyncClient(trust_env=False) as http:
        for why, headers in _bad_tokens(keycloak, server).items():
            for tool in TOOL_SCOPES[server]:
                for named in ({}, {"Mcp-Method": "tools/call", "Mcp-Name": tool}):
                    refused = await http.post(
                        url,
                        json=question("tools/call", name=tool, arguments={}),
                        headers={**ACCEPT, **named, **headers},
                    )
                    assert refused.status_code == 401, (why, tool)
            for method in ("tools/list", "initialize", "ping", "resources/list", "server/discover"):
                asked = await http.post(url, json=question(method), headers={**ACCEPT, **headers})
                assert asked.status_code == 401, (why, method)
            for verb in ("GET", "DELETE", "PUT", "OPTIONS"):
                answer = await http.request(verb, url, headers={**ACCEPT, **headers})
                assert answer.status_code == 401, (why, verb)
            in_address = await http.post(
                f"{url}?access_token={keycloak.token_for(ALICE, server)}",
                json=question("tools/list"),
                headers={**ACCEPT, **headers},
            )
            assert in_address.status_code == 401


@pytest.mark.parametrize("server", RESOURCES)
async def test_a_client_is_told_where_to_sign_in(
    servers: ServerUrls, keycloak: FakeKeycloak, server: ServerName
) -> None:
    url, resource = url_of(servers, server), RESOURCES[server]
    async with httpx2.AsyncClient(trust_env=False) as http:
        refused = await http.post(url, json=question("tools/list"), headers=ACCEPT)
        own = resource.removesuffix("/mcp")
        address = f"{own}/.well-known/oauth-protected-resource/mcp"
        assert f'resource_metadata="{address}"' in refused.headers["www-authenticate"]
        reached = url.removesuffix("/mcp") + address.removeprefix(own)
        said = (await http.get(reached)).json()
        assert said["resource"] == resource
        assert said["authorization_servers"] == [keycloak.issuer]
        assert said["scopes_supported"] == [READ_SCOPE[server]]
        # That is the only other address there is.
        for path in ("/", "/docs", "/mcp/", "/sse", "/.well-known/oauth-authorization-server"):
            nothing = await http.get(url.removesuffix("/mcp") + path, follow_redirects=False)
            assert nothing.status_code in (307, 404), path


async def test_the_servers_answer_503_while_keycloak_is_away(
    desk: Desk, keycloak: FakeKeycloak
) -> None:
    away = desk.settings.model_copy(update={"keycloak_host": "127.0.0.2", "keycloak_port": 9})
    async with serve_filings(away) as filings, serve_loan_book(away) as loan_book:
        servers = ServerUrls(filings=filings, loan_book=loan_book)
        async with httpx2.AsyncClient(trust_env=False) as http:
            for server in RESOURCES:
                url, token = url_of(servers, server), keycloak.token_for(DANA, server)
                answer = await ask(http, url, token, "tools/list")
                assert answer.status_code == 503
                assert answer.json()["error"] == "sign_in_unavailable"
                without = await http.post(url, json=question("tools/list"), headers=ACCEPT)
                assert without.status_code == 401
