"""Signs the two demo people in at the desk, by going through its pages as a browser would.

    uv run python -m tests.support.desk_sign_in            # alice and bob
    uv run python -m tests.support.desk_sign_in --headers alice > "$ALICE"

It is for scripts and for curl. A person opens http://desk.localhost:8000 and signs in there. With
``--headers`` it writes the two headers that a request to the job API needs, for ``curl -H @FILE``:
the cookie of a new session, and the token that goes with it. Treat that file as a password.

It needs the job API and Keycloak of the Compose stack, and it knows the made-up password of the
demo people. So it is no use for anybody else's Keycloak.
"""

import argparse
import asyncio
import sys

import httpx2
from pydantic import SecretStr

from loan_desk.api.session import CSRF_FIELD, CSRF_HEADER, SESSION_COOKIE
from loan_desk.settings import MissingSecret, Settings
from tests.support.browser import Browser
from tests.support.keycloak_sign_in import SignInFailed


async def sign_in_at_the_desk(
    browser: Browser, settings: Settings, person: str, *, password: SecretStr | None = None
) -> None:
    """From the desk's page to Keycloak's, and back."""
    password = password or settings.demo_password
    if password is None:
        raise MissingSecret("DESK_DEMO_PASSWORD is not set. Copy the line from .env.example.")
    await browser.open(settings.desk_url)
    await browser.follow("Sign in")
    if browser.address.startswith(settings.sign_in_issuer):  # it doesn't know this browser yet
        await browser.press("Sign In", username=person, password=password.get_secret_value())
    if browser.address != f"{settings.desk_url}/" or browser.cookie(SESSION_COOKIE) is None:
        where = "Keycloak" if browser.address.startswith(settings.sign_in_issuer) else "the desk"
        raise SignInFailed(f"{person} didn't get past {where}: {browser.shows()[:300]}")


def headers_of(browser: Browser) -> dict[str, str]:
    """What another program needs to act in this session."""
    token = browser.page.text.partition(f'name="{CSRF_FIELD}" value="')[2].partition('"')[0]
    return {"Cookie": f"{SESSION_COOKIE}={browser.cookie(SESSION_COOKIE)}", CSRF_HEADER: token}


async def _sign_in(settings: Settings, person: str) -> dict[str, str]:
    async with Browser.for_desk(settings) as browser:
        await sign_in_at_the_desk(browser, settings, person)
        until = browser.shows().partition(" until ")[2].partition(" Sign out")[0]
        print(f"{person} is signed in until {until}", file=sys.stderr)
        return headers_of(browser)


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tests.support.desk_sign_in",
        description="Sign the demo people in at the desk.",
    )
    parser.add_argument("people", nargs="*", default=["alice", "bob"], metavar="NAME")
    parser.add_argument(
        "--headers", action="store_true", help="write out what curl needs, for one person"
    )
    parsed = parser.parse_args(arguments)
    if parsed.headers and len(parsed.people) != 1:
        parser.error("--headers needs one name")
    settings = Settings()
    try:
        for person in parsed.people:
            headers = asyncio.run(_sign_in(settings, person))
            if parsed.headers:
                print("\n".join(f"{name}: {value}" for name, value in headers.items()))
    except (MissingSecret, SignInFailed) as error:
        print(f"Not signed in: {error}", file=sys.stderr)
        return 1
    except httpx2.TransportError:
        print(
            f"The desk or Keycloak doesn't answer. Is {settings.desk_url} up? "
            "Start both with: docker compose up --detach --wait",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
