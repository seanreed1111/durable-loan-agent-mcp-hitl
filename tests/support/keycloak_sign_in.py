"""Signs the two demo people in, by filling in Keycloak's own login page as a browser would.

    uv run python -m tests.support.keycloak_sign_in

It needs the Keycloak of the Compose stack: `docker compose up --detach --wait keycloak`. It signs
alice in for the agent, and bob to decide on proposals. Both sign-ins last 8 hours. Name others as
`USER:CLIENT`, such as `alice:desk-web`. With `--token SERVER` it keeps nothing and writes out a
token for one server, which lasts half an hour, to try the server with another MCP client.

Phase 7 brings a page to sign in on. Until then the programs read the sign-ins from a folder, one
file each, and this is the only thing that writes there. It knows the made-up password of the demo
people and is no use for anybody else's Keycloak.
"""

import argparse
import base64
import datetime as dt
import hashlib
import html
import json
import re
import secrets
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx2
from pydantic import SecretStr

from loan_desk.auth.file_token_source import sign_in_file
from loan_desk.auth.scopes import CLIENT_SCOPES, RESOURCES, ClientId, scopes_at
from loan_desk.clock import show_time
from loan_desk.settings import MissingSecret, Settings

# Keycloak sends the browser back here with a code. Nothing listens there yet: the address of the
# redirect is all that this needs, so it never follows it.
REDIRECT_URI = "http://desk.localhost:8000/oauth/callback"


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
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    endpoint = f"{settings.keycloak_url}/protocol/openid-connect"
    with _Browser(settings) as browser:
        page = browser.request(
            "GET",
            f"{endpoint}/auth",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT_URI,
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
        code = _code_in(page, state, settings.sign_in_issuer)
        answer = browser.http.post(
            f"{endpoint}/token",
            auth=(client_id, settings.client_secret(client_id).get_secret_value()),
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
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


def _code_in(page: httpx2.Response, state: str, issuer: str) -> str:
    location = page.headers.get("location")
    if location is None:
        raise SignInFailed("Keycloak doesn't take this name and password.")
    said = {name: values[0] for name, values in parse_qs(urlsplit(location).query).items()}
    if not location.startswith(f"{REDIRECT_URI}?") or said.get("state") != state:
        raise SignInFailed("This isn't the answer to our question.")
    if said.get("iss") != issuer:
        raise SignInFailed(f"The answer is from {said.get('iss')}, and not from {issuer}.")
    if "code" not in said:
        raise SignInFailed(f"{said.get('error')}: {said.get('error_description')}")
    return said["code"]


def save(folder: Path, person: str, client_id: ClientId, refresh_token: str) -> Path:
    """Only this computer's user can open the folder. In Compose, the workers run as another user,
    and are given the inner folder of the agent. So what is in there has to be readable for them."""
    file = sign_in_file(folder, client_id, person)
    file.parent.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    is_for_workers = client_id == "desk-agent"
    file.parent.chmod(0o755 if is_for_workers else 0o700)
    new = file.with_name(f".{uuid4().hex}")
    new.touch(mode=0o600)
    new.write_text(json.dumps({"refresh_token": refresh_token}))
    new.chmod(0o644 if is_for_workers else 0o600)
    new.replace(file)
    return file


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tests.support.keycloak_sign_in",
        description="Sign the demo people in at the local Keycloak.",
    )
    parser.add_argument(
        "sign_ins",
        nargs="*",
        default=["alice:desk-agent", "bob:desk-web"],
        metavar="USER:CLIENT",
        help="who, and for which program: desk-agent or desk-web "
        "(default: alice:desk-agent bob:desk-web)",
    )
    parser.add_argument(
        "--token",
        choices=RESOURCES,
        metavar="SERVER",
        help="keep nothing, and write out a token for this server: filings or loanbook",
    )
    parsed = parser.parse_args(arguments)
    chosen = [tuple(item.rpartition(":")) for item in parsed.sign_ins]
    if parsed.token and len(chosen) != 1:
        parser.error("--token needs one USER:CLIENT")
    settings = Settings()
    try:
        for person, _, client_id in chosen:
            if client_id not in CLIENT_SCOPES:
                parser.error("write each one as USER:desk-agent or USER:desk-web")
            if parsed.token:
                only = scopes_at(client_id, parsed.token)
                print(sign_in(settings, person, client_id, scopes=only)["access_token"])
                continue
            answer = sign_in(settings, person, client_id)
            save(settings.sign_in_folder, person, client_id, answer["refresh_token"])
            ends = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=answer["refresh_expires_in"])
            print(f"{person} is signed in for {client_id} until {show_time(ends)}.")
            missing = CLIENT_SCOPES[client_id] - set(answer["scope"].split())
            if missing:
                print(f"  Not allowed for {person}: {', '.join(sorted(missing))}")
    except (MissingSecret, SignInFailed) as error:
        print(f"Not signed in: {error}", file=sys.stderr)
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
