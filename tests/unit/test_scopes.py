"""The realm that Compose gives to Keycloak says the same as ``auth/scopes.py``."""

import json

from loan_desk.auth.scopes import (
    CLIENT_SCOPES,
    READ_SCOPE,
    RESOURCES,
    ROLES,
    TOOL_SCOPES,
    ServerName,
    scopes_at,
)
from tests.support import ROOT

REALM = json.loads((ROOT / "deploy" / "keycloak" / "desk-realm.json").read_text())
CLIENTS = {client["clientId"]: client for client in REALM["clients"]}
SCOPES = {scope["name"]: scope for scope in REALM["clientScopes"]}


def test_only_the_approve_scope_can_decide_and_the_agent_cant_have_it() -> None:
    needs = {tool: scope for tools in TOOL_SCOPES.values() for tool, scope in tools.items()}
    assert [t for t, scope in needs.items() if scope == "loanbook:approve"] == [
        "decide_change_set",
        "renew_change_set",
    ]
    assert [c for c, scopes in CLIENT_SCOPES.items() if "loanbook:approve" in scopes] == [
        "desk-web"
    ]
    assert [c for c, scopes in CLIENT_SCOPES.items() if "loanbook:propose" in scopes] == [
        "desk-agent"
    ]
    assert scopes_at("desk-agent", "loanbook") == {"loanbook:read", "loanbook:propose"}
    assert scopes_at("desk-web", "filings") == {"filings:read"}


def test_keycloak_gives_each_program_the_same_scopes() -> None:
    assert set(CLIENTS) == set(CLIENT_SCOPES)
    for name, client in CLIENTS.items():
        assert set(client["optionalClientScopes"]) == CLIENT_SCOPES[name]
        assert client["defaultClientScopes"] == ["identity"]


def test_the_two_write_scopes_need_a_role() -> None:
    mapped = {m["clientScope"]: m["roles"] for m in REALM["scopeMappings"]}
    assert mapped == {scope: [role] for scope, role in ROLES.items()}
    assert {role["name"] for role in REALM["roles"]["realm"]} == set(ROLES.values())


def test_each_scope_makes_a_token_out_to_its_own_server() -> None:
    servers: tuple[ServerName, ...] = ("filings", "loanbook")
    for server in servers:
        for scope in {READ_SCOPE[server], *TOOL_SCOPES[server].values()}:
            (mapper,) = SCOPES[scope]["protocolMappers"]
            assert mapper["config"]["included.custom.audience"] == RESOURCES[server]


def test_there_is_no_easy_way_round_the_login_page() -> None:
    for client in CLIENTS.values():
        assert client["publicClient"] is client["fullScopeAllowed"] is False
        assert client["attributes"]["pkce.code.challenge.method"] == "S256"
        for shortcut in ("implicitFlow", "directAccessGrants", "serviceAccounts"):
            assert client[f"{shortcut}Enabled"] is False
    assert REALM["registrationAllowed"] is REALM["editUsernameAllowed"] is False


def test_a_token_lasts_half_an_hour_and_a_sign_in_eight() -> None:
    assert REALM["accessTokenLifespan"] == 30 * 60
    assert REALM["ssoSessionIdleTimeout"] == REALM["ssoSessionMaxLifespan"] == 8 * 60 * 60


def test_the_realm_holds_no_secret_and_people_keep_their_ids() -> None:
    """The secrets come from .env. The ids are in the loan book, so they have to outlast a new
    Keycloak container, which starts from this file again."""
    secrets = [client["secret"] for client in CLIENTS.values()]
    secrets += [c["value"] for user in REALM["users"] for c in user["credentials"]]
    assert all(secret.startswith("${DESK_") for secret in secrets)
    assert {user["username"]: user["realmRoles"] for user in REALM["users"]} == {
        "alice": ["analyst"],
        "bob": ["approver"],
    }
    assert len({user["id"] for user in REALM["users"]}) == 2
