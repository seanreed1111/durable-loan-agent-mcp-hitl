"""Which tokens a server takes. They are signed here, with the keys of a stand-in for Keycloak."""

import asyncio
import base64
import datetime as dt
import hmac
import json
import time
from collections.abc import Callable
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from loan_desk.auth.scopes import RESOURCES
from loan_desk.auth.verifier import KeycloakUnreachable, KeycloakVerifier, SigningKeys, actor_of
from loan_desk.clock import SystemClock
from tests.support import ALICE, FixedClock
from tests.support.fake_keycloak import FakeKeycloak, SigningKey

LOAN_BOOK, FILINGS = RESOURCES["loanbook"], RESOURCES["filings"]
GOOD: dict[str, Any] = {"aud": LOAN_BOOK, "scope": "loanbook:propose loanbook:read"}


@pytest.fixture
def verifier(keycloak: FakeKeycloak) -> KeycloakVerifier:
    return KeycloakVerifier("loanbook", keycloak.issuer, SigningKeys(keycloak.url, SystemClock()))


async def test_a_good_token_names_the_person_the_program_and_what_they_may_do(
    keycloak: FakeKeycloak, verifier: KeycloakVerifier
) -> None:
    checked = await verifier.verify_token(keycloak.sign(**GOOD))
    assert checked is not None
    assert actor_of(checked) == ALICE
    assert checked.scopes == ["loanbook:propose", "loanbook:read"]
    assert checked.resource == LOAN_BOOK
    assert checked.expires_at is not None
    assert checked.expires_at > time.time() + 1700


@pytest.mark.parametrize(
    "wrong",
    [
        {"aud": FILINGS},  # made out to the other server
        {"aud": [LOAN_BOOK, FILINGS]},  # good at both, so either could use it at the other
        {"aud": f"{LOAN_BOOK}/"},
        {"aud": "account"},
        {"aud": None},
        {"iss": "http://keycloak.localhost:8080/realms/master"},
        {"iss": None},
        {"exp": int(time.time()) - 6},  # the clocks may differ by 5 seconds
        {"exp": None},
        {"nbf": int(time.time()) + 10**8},  # it counts from when the tests are collected
        {"iat": int(time.time()) + 10**8},
        {"iat": None},
        {"typ": "ID"},
        {"typ": "Refresh"},
        {"typ": None},
        {"sub": None},
        {"sub": ""},
        {"azp": None},
        {"azp": "account-console"},  # a program of Keycloak's own
        {"scope": None},
        {"preferred_username": None},
        {"preferred_username": ["Alice"]},
    ],
    ids=str,
)
async def test_a_token_with_anything_wrong_in_it_is_refused(
    keycloak: FakeKeycloak, verifier: KeycloakVerifier, wrong: dict[str, Any]
) -> None:
    assert await verifier.verify_token(keycloak.sign(**(GOOD | wrong))) is None
    assert await verifier.verify_token(keycloak.sign(**GOOD)) is not None


def _part(value: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()


def _unsigned(keycloak: FakeKeycloak) -> str:
    body = keycloak.sign(**GOOD).split(".")[1]
    return f"{_part({'alg': 'none', 'typ': 'JWT', 'kid': keycloak.key.id})}.{body}."


def _changed_afterwards(keycloak: FakeKeycloak) -> str:
    header, _, signature = keycloak.sign(**GOOD).split(".")
    return f"{header}.{keycloak.sign(**GOOD, sub='id-of-dana').split('.')[1]}.{signature}"


def _by_somebody_else_under_the_same_key_id(keycloak: FakeKeycloak) -> str:
    other = SigningKey()
    other.id = keycloak.key.id
    return keycloak.sign(key=other, **GOOD)


def _with_the_public_key_as_a_password(keycloak: FakeKeycloak) -> str:
    """Anybody has the public key. It must never count as a shared secret."""
    public = keycloak.key.private.public_key()
    pem = public.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    body = keycloak.sign(**GOOD).split(".")[1]
    signed = f"{_part({'alg': 'HS256', 'typ': 'JWT', 'kid': keycloak.key.id})}.{body}"
    signature = hmac.digest(pem, signed.encode(), "sha256")
    return f"{signed}.{base64.urlsafe_b64encode(signature).rstrip(b'=').decode()}"


def _with_a_key_that_it_brings_along(keycloak: FakeKeycloak) -> str:
    other = SigningKey()
    claims = jwt.decode(keycloak.sign(**GOOD), options={"verify_signature": False})
    headers = {"kid": keycloak.key.id, "jwk": other.public, "jku": "http://127.0.0.1:9/certs"}
    return jwt.encode(claims, other.private, algorithm="RS256", headers=headers)


@pytest.mark.parametrize(
    "forge",
    [
        _unsigned,
        _changed_afterwards,
        _by_somebody_else_under_the_same_key_id,
        _with_the_public_key_as_a_password,
        _with_a_key_that_it_brings_along,
        lambda _: "",
        lambda _: "Alice",
        lambda _: "a.b.c",
        lambda _: "\N{SNOWMAN}.e30.e30",
    ],
)
async def test_a_forged_token_is_refused(
    keycloak: FakeKeycloak, verifier: KeycloakVerifier, forge: Callable[[FakeKeycloak], str]
) -> None:
    assert await verifier.verify_token(forge(keycloak)) is None


async def test_the_agent_cant_approve_even_if_keycloak_says_so(
    keycloak: FakeKeycloak, verifier: KeycloakVerifier
) -> None:
    everything = "loanbook:approve loanbook:propose loanbook:read filings:read openid"
    for client, expected in (
        ("desk-agent", ["loanbook:propose", "loanbook:read"]),
        ("desk-web", ["loanbook:approve", "loanbook:read"]),
    ):
        token = keycloak.sign(aud=LOAN_BOOK, scope=everything, azp=client)
        checked = await verifier.verify_token(token)
        assert checked is not None
        assert checked.scopes == expected


# --- Keycloak's keys --------------------------------------------------------------------


async def test_the_keys_are_fetched_once_and_again_after_an_hour(keycloak: FakeKeycloak) -> None:
    clock = FixedClock(dt.datetime(2026, 12, 30, tzinfo=dt.UTC))
    keys = SigningKeys(keycloak.url, clock)
    await asyncio.gather(*(keys.find(keycloak.key.id) for _ in range(5)))
    assert keycloak.asked == ["certs"]
    clock.moment += dt.timedelta(minutes=61)
    assert await keys.find(keycloak.key.id) is not None
    assert keycloak.asked == ["certs"] * 2


async def test_a_new_key_is_found_and_made_up_ones_dont_keep_keycloak_busy(
    keycloak: FakeKeycloak,
) -> None:
    clock = FixedClock(dt.datetime(2026, 12, 30, tzinfo=dt.UTC))
    keys = SigningKeys(keycloak.url, clock)
    before = keycloak.key
    assert await keys.find(before.id) is not None
    for number in range(20):
        assert await keys.find(f"made up {number}") is None
    assert keycloak.asked == ["certs"]
    try:
        keycloak.key = SigningKey()  # as after a new start with an empty database
        clock.moment += dt.timedelta(seconds=6)
        assert await keys.find(keycloak.key.id) is not None
        assert await keys.find(before.id) is None
    finally:
        keycloak.key = before


async def test_nobody_is_let_in_while_keycloak_is_away(keycloak: FakeKeycloak) -> None:
    away = SigningKeys("http://127.0.0.1:9/realms/desk", SystemClock())
    verifier = KeycloakVerifier("loanbook", keycloak.issuer, away)
    with pytest.raises(KeycloakUnreachable, match="gives no keys"):
        await verifier.verify_token(keycloak.sign(**GOOD))


async def test_a_keycloak_that_hangs_holds_up_one_caller_and_not_the_rest(
    keycloak: FakeKeycloak,
) -> None:
    clock = FixedClock(dt.datetime(2026, 12, 30, tzinfo=dt.UTC))
    keys = SigningKeys(keycloak.url, clock)
    assert await keys.find(keycloak.key.id) is not None
    connected, over = asyncio.Event(), asyncio.Event()

    async def hang(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connected.set()
        await over.wait()
        writer.close()

    async with await asyncio.start_server(hang, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        keys._url = f"http://127.0.0.1:{port}/certs"
        clock.moment += dt.timedelta(minutes=5)
        asking = [asyncio.create_task(keys.find(f"made up {number}")) for number in range(4)]
        await connected.wait()
        assert await keys.find(keycloak.key.id) is not None  # a key it has needs no answer
        assert not any(task.done() for task in asking)
        over.set()  # Keycloak hangs up, as a time-out would
        ended = await asyncio.gather(*asking, return_exceptions=True)
    assert all(isinstance(error, KeycloakUnreachable) for error in ended)
    said = [str(error) for error in ended]
    assert sum("just now" in text for text in said) == 3  # only the first one had to wait

    keys._url = f"{keycloak.url}/protocol/openid-connect/certs"
    clock.moment += dt.timedelta(seconds=6)
    assert await keys.find("made up") is None
