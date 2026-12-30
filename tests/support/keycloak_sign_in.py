"""Gets tokens straight from Keycloak, by filling in its login page as a browser would.

    uv run python -m tests.support.keycloak_sign_in alice:desk-agent filings

This writes out a token for one server, which lasts half an hour, to try the server with another
MCP client. The desk isn't part of it and keeps nothing of it. To sign in at the desk, open its
page, or use ``tests/support/desk_sign_in.py`` in a script.

It knows the made-up password of the demo people and is no use for anybody else's Keycloak.
"""

import argparse
import base64
import hashlib
import html
import re
import secrets
import sys
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
from pydantic import SecretStr

from loan_desk.auth.scopes import CLIENT_SCOPES, RESOURCES, ClientId, scopes_at
from loan_desk.settings import MissingSecret, Settings


class SignInFailed(Exception):
    """Keycloak didn't let this person in, or not for this program."""


def sign_in(
    settings: Settings,
    person: str,
    client_id: ClientId,
    *,
    password: SecretStr | None = None,
    scopes: frozenset[str] | None = None,
) -> dict[str, Any]:
    """The answer of Keycloak's token endpoint. Asks for every scope of the program by default."""
    password = password or settings.demo_password
    if password is None:
        raise MissingSecret("DESK_DEMO_PASSWORD is not set. Copy the line from .env.example.")
    verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(16)
    # Keycloak sends the browser back to the desk with a code. The address of that redirect is all
    # that this needs, so it never follows it.
    redirect_uri = f"{settings.desk_url}/oauth/callback"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    endpoint = f"{settings.keycloak_url}/protocol/openid-connect"
    with _Browser(settings) as browser:
        page = browser.request(
            "GET",
            f"{endpoint}/auth",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": " ".join(sorted(scopes or CLIENT_SCOPES[client_id])),
                "state": state,
                "code_challenge": challenge.rstrip(b"=").decode(),
                "code_challenge_method": "S256",
            },
        )
        if page.status_code == 200:
            form = re.search(r'<form[^>]*\baction="([^"]+)"', page.text)
            if form is None:
                raise SignInFailed("Keycloak shows no login form.")
            page = browser.request(
                "POST",
                html.unescape(form[1]),
                data={"username": person, "password": password.get_secret_value()},
            )
        code = _code_in(page, state, settings)
        answer = browser.http.post(
            f"{endpoint}/token",
            auth=(client_id, settings.client_secret(client_id).get_secret_value()),
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
        ).json()
    if "refresh_token" not in answer:
        raise SignInFailed(f"Keycloak gives {client_id} no token: {answer.get('error')}")
    return answer


class _Browser:
    """An HTTP client that keeps cookies the way a browser does for *.localhost addresses. httpx2
    wouldn't send Keycloak's, because they are marked as secure and this is plain HTTP."""

    def __init__(self, settings: Settings) -> None:
        self.http = httpx2.Client(trust_env=False, timeout=30)
        self._cookies: dict[str, str] = {}
        # Keycloak's pages link to its own name, which this computer may not know.
        self._named = f"http://{urlsplit(settings.sign_in_issuer).netloc}/"
        self._reached = f"http://{urlsplit(settings.keycloak_url).netloc}/"

    def __enter__(self) -> "_Browser":
        return self

    def __exit__(self, *_: object) -> None:
        self.http.close()

    def request(self, method: str, url: str, **options: Any) -> httpx2.Response:
        if url.startswith(self._named):
            url = self._reached + url.removeprefix(self._named)
        cookies = "; ".join(f"{name}={value}" for name, value in self._cookies.items())
        answer = self.http.request(method, url, headers={"Cookie": cookies}, **options)
        for line in answer.headers.get_list("set-cookie"):
            name, _, value = line.partition(";")[0].partition("=")
            self._cookies[name] = value
        return answer


def _code_in(page: httpx2.Response, state: str, settings: Settings) -> str:
    location = page.headers.get("location")
    if location is None:
        raise SignInFailed("Keycloak doesn't take this name and password.")
    said = {name: values[0] for name, values in parse_qs(urlsplit(location).query).items()}
    if (
        not location.startswith(f"{settings.desk_url}/oauth/callback?")
        or said.get("state") != state
    ):
        raise SignInFailed("This isn't the answer to our question.")
    if said.get("iss") != settings.sign_in_issuer:
        raise SignInFailed(f"The answer is from {said.get('iss')}, not from our Keycloak.")
    if "code" not in said:
        raise SignInFailed(f"{said.get('error')}: {said.get('error_description')}")
    return said["code"]


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tests.support.keycloak_sign_in",
        description="Write out a token of a demo person, for one server.",
    )
    parser.add_argument(
        "who", metavar="USER:CLIENT", help="such as alice:desk-agent or bob:desk-web"
    )
    parser.add_argument("server", choices=RESOURCES, metavar="SERVER", help="filings or loanbook")
    parsed = parser.parse_args(arguments)
    person, _, client_id = parsed.who.rpartition(":")
    if client_id not in CLIENT_SCOPES or not person:
        parser.error("write who as USER:desk-agent or USER:desk-web")
    settings = Settings()
    try:
        only = scopes_at(client_id, parsed.server)
        print(sign_in(settings, person, client_id, scopes=only)["access_token"])
    except (MissingSecret, SignInFailed) as error:
        print(f"No token: {error}", file=sys.stderr)
        return 1
    except httpx2.TransportError:
        print(
            f"Keycloak doesn't answer at {settings.keycloak_url}. "
            "Start it with: docker compose up --detach --wait keycloak",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
