import pytest
from pydantic import SecretStr

from loan_desk.auth.sealing import Fingerprint, Sealer

KEY = SecretStr("a-key-FAKEFAKEFAKE-of-32-characters")
OTHER = SecretStr("another-key-FAKEFAKEFAKE-32-characters")


def test_only_the_same_key_use_and_place_open_a_value() -> None:
    sealed = Sealer(KEY, "web").seal("a token", "alice")
    assert Sealer(KEY, "web").open(sealed, "alice") == "a token"
    assert b"token" not in sealed
    for sealer, place in (
        (Sealer(OTHER, "web"), "alice"),
        (Sealer(KEY, "agent"), "alice"),
        (Sealer(KEY, "web"), "bob"),
    ):
        assert sealer.open(sealed, place) is None


def test_a_changed_or_broken_value_doesnt_open() -> None:
    sealer = Sealer(KEY, "web")
    sealed = sealer.seal("a token", "alice")
    for number in range(len(sealed)):
        changed = bytearray(sealed)
        changed[number] ^= 1
        assert sealer.open(bytes(changed), "alice") is None
    for broken in (b"", b"x", sealed[:12], sealed[:-1], sealed + b"x"):
        assert sealer.open(broken, "alice") is None


def test_the_same_value_looks_different_each_time() -> None:
    sealer = Sealer(KEY, "web")
    assert len({sealer.seal("a token", "alice") for _ in range(100)}) == 100


@pytest.mark.parametrize("other", [Fingerprint(OTHER, "session"), Fingerprint(KEY, "csrf")])
def test_a_fingerprint_belongs_to_its_key_and_use(other: Fingerprint) -> None:
    mine = Fingerprint(KEY, "session")
    assert mine.of("a cookie") == Fingerprint(KEY, "session").of("a cookie")
    assert mine.of("a cookie") != mine.of("another cookie")
    assert mine.of("a cookie") != other.of("a cookie")
