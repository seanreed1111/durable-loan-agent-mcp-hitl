"""Encrypts what is kept in the database, with a key that isn't in the database.

There are two keys in ``.env``: one for what the agent signs in with, and one for what people in the
browser do. The worker only has the first. Each use of a key gets a key of its own from it, so that
nothing made for one use can pass for another.

A value that can't be read, because the key is a new one or somebody has changed it, counts as not
there. The person then signs in again.
"""

import hmac
import secrets
from hashlib import sha256

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import SecretStr

_NONCE_BYTES = 12


def _key_for(purpose: str, key: SecretStr) -> bytes:
    info = f"loan-desk/v1/{purpose}".encode()
    return HKDF(algorithm=SHA256(), length=32, salt=None, info=info).derive(
        key.get_secret_value().encode()
    )


class Sealer:
    """AES-256-GCM. A sealed value only opens in the ``place`` that it was sealed for, so nobody who
    can write to the database can pass off one person's value as another's."""

    def __init__(self, key: SecretStr, purpose: str) -> None:
        self._cipher = AESGCM(_key_for(purpose, key))

    def seal(self, value: str, place: str) -> bytes:
        nonce = secrets.token_bytes(_NONCE_BYTES)
        return nonce + self._cipher.encrypt(nonce, value.encode(), place.encode())

    def open(self, sealed: bytes, place: str) -> str | None:
        nonce, rest = sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:]
        try:
            return self._cipher.decrypt(nonce, rest, place.encode()).decode()
        except (InvalidTag, ValueError):
            return None


class Fingerprint:
    """Turns a secret into another text that says nothing about it. Only this key gives the same."""

    def __init__(self, key: SecretStr, purpose: str) -> None:
        self._key = _key_for(purpose, key)

    def of(self, secret: str) -> str:
        return hmac.new(self._key, secret.encode(), sha256).hexdigest()
