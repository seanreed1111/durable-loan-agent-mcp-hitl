"""What the desk makes of the browser's answer from Keycloak, checked one lie at a time.

``tests/integration/test_sign_in.py`` goes the whole way through the pages.
"""

import datetime as dt
import time
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from loan_desk.auth.login import Login, NewSignIn, SignInRefused
from loan_desk.auth.verifier import KeycloakRefuses, KeycloakUnreachable, SigningKeys
from loan_desk.clock import SystemClock
from loan_desk.settings import Settings
from tests.support.fake_keycloak import SECRETS, FakeKeycloak, SigningKey


class MovableClock:
    def __init__(self) -> None:
        self.ahead = dt.timedelta(0)

    def now(self) -> dt.datetime:
        return SystemClock().now() + self.ahead


def settings_for(keycloak: FakeKeycloak, **changes: object) -> Settings:
    return Settings.model_validate(
        {
            "keycloak_port": keycloak.port,
            "agent_client_secret": SECRETS["desk-agent"],
            "web_client_secret": SECRETS["desk-web"],
            "agent_tokens_key": "agent-tokens-key-FAKEFAKEFAKE-for-tests",
            "web_tokens_key": "web-tokens-key-FAKEFAKEFAKE-for-tests",
            **changes,
        }
    )


def login_at(settings: Settings, clock: MovableClock | None = None) -> Login:
    clock = clock or MovableClock()
    return Login(settings, SigningKeys(settings.keycloak_url, SystemClock()), clock)


def answer_to(keycloak: FakeKeycloak, address: str, person: str = "alice") -> dict[str, str]:
    """What Keycloak has the browser bring back, once this person has given their password."""
    sign_in = keycloak.remember(person)
    back = httpx2.get(
        address.replace(keycloak.issuer, keycloak.url),
        headers={"Cookie": f"FAKE_KEYCLOAK={sign_in.id}"},
        trust_env=False,
    )
    query = parse_qs(urlsplit(back.headers["location"]).query)
    return {name: values[0] for name, values in query.items()}


async def sign_in(login: Login, keycloak: FakeKeycloak, **changes: str) -> NewSignIn:
    address, cookie = login.begin()
    return await login.finish(login.pending(cookie), answer_to(keycloak, address) | changes)


async def test_a_good_answer_says_who_it_is_and_for_how_long(keycloak: FakeKeycloak) -> None:
    keycloak.sign_in_seconds = 3600
    new = await sign_in(login_at(settings_for(keycloak)), keycloak)
    assert (new.person.subject, new.person.name) == ("id-of-alice", "Alice")
    assert new.person.client_id == "desk-web"
    assert not new.is_nearly_over
    left = new.ends - SystemClock().now()
    assert dt.timedelta(minutes=59) < left <= dt.timedelta(hours=1)


def test_every_sign_in_asks_its_own_question(keycloak: FakeKeycloak) -> None:
    login = login_at(settings_for(keycloak))
    asked = [parse_qs(urlsplit(login.begin()[0]).query) for _ in range(20)]
    for name in ("state", "nonce", "code_challenge"):
        assert len({question[name][0] for question in asked}) == 20
        assert min(len(question[name][0]) for question in asked) >= 43
    assert {question["code_challenge_method"][0] for question in asked} == {"S256"}
    assert {question["redirect_uri"][0] for question in asked} == {
        "http://desk.localhost:8000/oauth/callback"
    }


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"state": "another"}, "answer to another sign-in"),
        ({"state": ""}, "answer to another sign-in"),
        ({"state": "ünusual"}, "answer to another sign-in"),
        ({"iss": "http://evil.example/realms/desk"}, "isn't from the desk's own Keycloak"),
        ({"iss": ""}, "isn't from the desk's own Keycloak"),
        ({"code": ""}, "didn't sign you in"),
        ({"error": "access_denied"}, "didn't sign you in"),
        ({"code": "made-up"}, "doesn't take this answer"),
    ],
)
async def test_an_answer_that_was_changed_on_the_way(
    keycloak: FakeKeycloak, changes: dict[str, str], why: str
) -> None:
    with pytest.raises(SignInRefused, match=why):
        await sign_in(login_at(settings_for(keycloak)), keycloak, **changes)
    asked_for_tokens = "token" in keycloak.asked
    assert asked_for_tokens == (changes.get("code") == "made-up")


@pytest.mark.parametrize(
    "changes",
    [
        {"nonce": "another"},
        {"nonce": None},
        {"iss": "http://evil.example/realms/desk"},
        {"iss": None},
        {"aud": "desk-agent"},
        {"aud": ["desk-web", "somebody-else"]},
        {"aud": None},
        {"azp": "desk-agent"},
        {"azp": None},
        {"typ": "Bearer"},
        {"exp": int(time.time()) - 120},
        {"exp": None},
        {"iat": None},
        {"iat": int(time.time()) + 600},
        {"sub": "id-of-bob"},  # and the access token is Alice's
        {"sub": ""},
        {"sub": None},
        {"preferred_username": ""},
        {"key": SigningKey()},
    ],
    ids=str,
)
async def test_an_id_token_that_isnt_the_answer(
    keycloak: FakeKeycloak, changes: dict[str, object]
) -> None:
    keycloak.id_token_changes = changes
    with pytest.raises(SignInRefused):
        await sign_in(login_at(settings_for(keycloak)), keycloak)


async def test_the_answer_of_another_browser_is_no_use(keycloak: FakeKeycloak) -> None:
    """Somebody could send a link with their own answer, to have others work in their name."""
    login = login_at(settings_for(keycloak))
    address, _ = login.begin()
    _, other_cookie = login.begin()
    with pytest.raises(SignInRefused, match="answer to another sign-in"):
        await login.finish(login.pending(other_cookie), answer_to(keycloak, address))


async def test_a_code_is_no_use_without_the_secret_part_of_its_question(
    keycloak: FakeKeycloak,
) -> None:
    login = login_at(settings_for(keycloak))
    address, cookie = login.begin()
    stolen = answer_to(keycloak, address)
    pending = login.pending(cookie).model_copy(update={"code_verifier": "guessed" * 8})
    with pytest.raises(SignInRefused, match="doesn't take this answer"):
        await login.finish(pending, stolen)


def test_what_the_browser_keeps_in_between(keycloak: FakeKeycloak) -> None:
    clock = MovableClock()
    login = login_at(settings_for(keycloak), clock)
    address, cookie = login.begin()
    pending = login.pending(cookie)
    assert parse_qs(urlsplit(address).query)["state"] == [pending.state]
    for secret in (pending.state, pending.nonce, pending.code_verifier):
        assert secret not in cookie
        assert secret.encode() not in bytes.fromhex(cookie)
    other = login_at(settings_for(keycloak, web_tokens_key="a-new-key-FAKEFAKEFAKE-32-characters"))
    for reader, value in (
        (login, None),
        (login, ""),
        (login, "zz"),
        (login, cookie[:-2] + f"{int(cookie[-2:], 16) ^ 1:02x}"),
        (other, cookie),
    ):
        with pytest.raises(SignInRefused, match="didn't begin in this browser"):
            reader.pending(value)
    clock.ahead = dt.timedelta(minutes=10)
    with pytest.raises(SignInRefused, match="took too long"):
        login.pending(cookie)


async def test_what_is_wrong_with_the_set_up_isnt_the_persons_fault(
    keycloak: FakeKeycloak,
) -> None:
    wrong = login_at(settings_for(keycloak, web_client_secret="wrong-FAKEFAKEFAKE"))
    with pytest.raises(KeycloakRefuses, match="Is its secret"):
        await sign_in(wrong, keycloak)
    away = login_at(settings_for(keycloak, keycloak_host="127.0.0.2"))
    with pytest.raises(KeycloakUnreachable):
        await sign_in(away, keycloak)
