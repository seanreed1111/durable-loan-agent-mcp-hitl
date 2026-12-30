"""Stands in for Keycloak in tests: it signs tokens with a key of its own.

It has the two endpoints that the programs use, on a port of its own, and gives tokens by the rules
of ``deploy/keycloak/desk-realm.json``. ``tests/integration/test_keycloak.py`` checks the real one.
"""

import base64
import json
import threading
import time
from functools import cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from loan_desk.auth.scopes import CLIENT_SCOPES, RESOURCES, ROLES, ClientId, ServerName, scopes_at
from loan_desk.loanbook.models import Actor
from tests.support.keycloak_sign_in import save

SECRETS = {"desk-agent": "agent-FAKEFAKEFAKE", "desk-web": "web-FAKEFAKEFAKE"}
PEOPLE = {
    "alice": ("id-of-alice", "Alice", {"analyst"}),
    "bob": ("id-of-bob", "Bob", {"approver"}),
    "dana": ("id-of-dana", "Dana", {"approver"}),
    "zoe": ("id-of-zoe", "Zoe", {"analyst", "approver"}),
}


class SigningKey:
    def __init__(self) -> None:
        self.id = uuid4().hex
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    @property
    def public(self) -> dict[str, Any]:
        shown = RSAAlgorithm.to_jwk(self.private.public_key(), as_dict=True)
        return {**shown, "kid": self.id, "use": "sig", "alg": "RS256"}


class FakeKeycloak:
    def __init__(self) -> None:
        self.key = SigningKey()
        self.token_seconds = 1800
        self.has_ended = False  # every sign-in, as after 8 hours
        self.people = dict(PEOPLE)
        self.asked: list[str] = []  # the last part of each address
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                fake.asked.append(self.path.rpartition("/")[2])
                self._answer(200, {"keys": [fake.key.public]})

            def do_POST(self) -> None:
                fake.asked.append(self.path.rpartition("/")[2])
                sent = self.rfile.read(int(self.headers["content-length"])).decode()
                basic = self.headers.get("authorization", "").removeprefix("Basic ")
                client_id, _, secret = base64.b64decode(basic).decode().partition(":")
                form = {name: values[0] for name, values in parse_qs(sent).items()}
                self._answer(*fake._refresh(client_id, secret, form))

            def _answer(self, status: int, body: dict[str, Any]) -> None:
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_port
        self.issuer = f"http://keycloak.localhost:{self.port}/realms/desk"
        self.url = f"http://127.0.0.1:{self.port}/realms/desk"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def reset(self) -> None:
        """As it was at the start, but with the same key."""
        self.token_seconds, self.has_ended, self.people = 1800, False, dict(PEOPLE)
        self.asked.clear()

    def _refresh(
        self, client_id: str, secret: str, form: dict[str, str]
    ) -> tuple[int, dict[str, Any]]:
        if SECRETS.get(client_id) != secret:
            return 401, {"error": "unauthorized_client"}
        issued_to, _, name = form["refresh_token"].removeprefix("FAKEFAKEFAKE.").partition(".")
        if self.has_ended or issued_to != client_id or name not in self.people:
            return 400, {"error": "invalid_grant"}
        wanted = set(form["scope"].split())
        if not wanted <= CLIENT_SCOPES[client_id]:
            return 400, {"error": "invalid_scope"}
        subject, shown_name, roles = self.people[name]
        missing = {scope for scope, role in ROLES.items() if role not in roles}
        granted = wanted - missing
        audiences = [RESOURCES[n] for n in RESOURCES if any(s.startswith(f"{n}:") for s in granted)]
        token = self.sign(
            sub=subject,
            preferred_username=shown_name,
            azp=client_id,
            scope=" ".join(sorted(granted)),
            aud=audiences[0] if len(audiences) == 1 else audiences,
        )
        return 200, {"access_token": token, "scope": " ".join(sorted(granted))}

    def sign(self, *, key: SigningKey | None = None, **claims: Any) -> str:
        """A token with these claims, and otherwise what Keycloak puts in. None leaves one out."""
        key = key or self.key
        now = int(time.time())
        usual = {
            "iss": self.issuer,
            "iat": now,
            "exp": now + self.token_seconds,
            "typ": "Bearer",
            "sub": "id-of-alice",
            "preferred_username": "Alice",
            "azp": "desk-agent",
        }
        body = {name: value for name, value in (usual | claims).items() if value is not None}
        return jwt.encode(body, key.private, algorithm="RS256", headers={"kid": key.id})

    def token_for(
        self, actor: Actor, server: ServerName, scopes: frozenset[str] | set[str] | None = None
    ) -> str:
        """With every scope that the actor's program can have, unless a test names others."""
        client_id: ClientId = "desk-web" if actor.client_id == "desk-web" else "desk-agent"
        return self.sign(
            sub=actor.subject,
            preferred_username=actor.name,
            azp=client_id,
            scope=" ".join(sorted(scopes_at(client_id, server) if scopes is None else scopes)),
            aud=RESOURCES[server],
        )

    def save_sign_in(self, folder: Path, name: str, client_id: ClientId) -> Path:
        return save(folder, name, client_id, f"FAKEFAKEFAKE.{client_id}.{name}")


@cache
def fake_keycloak() -> FakeKeycloak:
    """The one of this test run. It goes on until the end."""
    return FakeKeycloak()
