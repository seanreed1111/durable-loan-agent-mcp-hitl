"""Which permission each tool needs, and which ones each program can have at all.

Keycloak decides what a person gets: ``loanbook:propose`` needs the role ``analyst``, and
``loanbook:approve`` the role ``approver``. It also refuses each program the scopes that aren't
its own. The servers don't rely on that second part. They go by ``CLIENT_SCOPES`` as well, so a
mistake in Keycloak's settings still can't let the agent approve anything.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

ServerName = Literal["filings", "loanbook"]
ClientId = Literal["desk-agent", "desk-web"]
Scope = Literal["filings:read", "loanbook:read", "loanbook:propose", "loanbook:approve"]

# The address that a token has to be made out to. It stays the same wherever the server listens,
# and ``deploy/keycloak/desk-realm.json`` has it too.
RESOURCES: Mapping[ServerName, str] = MappingProxyType(
    {
        "filings": "http://filings.localhost:8101/mcp",
        "loanbook": "http://loanbook.localhost:8102/mcp",
    }
)

# Without this one, a server answers nothing at all.
READ_SCOPE: Mapping[ServerName, Scope] = MappingProxyType(
    {"filings": "filings:read", "loanbook": "loanbook:read"}
)

TOOL_SCOPES: Mapping[ServerName, Mapping[str, Scope]] = MappingProxyType(
    {
        "filings": MappingProxyType(
            {
                "list_filings": "filings:read",
                "get_outline": "filings:read",
                "read_section": "filings:read",
                "search_filings": "filings:read",
                "compare_section": "filings:read",
                "has_quote": "filings:read",
                "flag_sections": "filings:read",
            }
        ),
        "loanbook": MappingProxyType(
            {
                "list_term_definitions": "loanbook:read",
                "get_term_history": "loanbook:read",
                "get_terms": "loanbook:read",
                "get_change_sets": "loanbook:read",
                "propose_changes": "loanbook:propose",
                "submit_change_set": "loanbook:propose",
                "withdraw_change_set": "loanbook:propose",
                "start_run": "loanbook:propose",
                "decide_change_set": "loanbook:approve",
                "renew_change_set": "loanbook:approve",
            }
        ),
    }
)

# The most that a program can have, whoever is signed in. ``desk-agent`` is the worker, and
# ``desk-web`` is what a person uses to decide.
CLIENT_SCOPES: Mapping[str, frozenset[Scope]] = MappingProxyType(
    {
        "desk-agent": frozenset({"filings:read", "loanbook:read", "loanbook:propose"}),
        "desk-web": frozenset({"filings:read", "loanbook:read", "loanbook:approve"}),
    }
)

# The role that a person needs in Keycloak. The other scopes need none.
ROLES: Mapping[Scope, str] = MappingProxyType(
    {"loanbook:propose": "analyst", "loanbook:approve": "approver"}
)


def scopes_at(client_id: ClientId, server: ServerName) -> frozenset[Scope]:
    """All that a program can ask for at one server."""
    here = {READ_SCOPE[server], *TOOL_SCOPES[server].values()}
    return CLIENT_SCOPES[client_id] & here
