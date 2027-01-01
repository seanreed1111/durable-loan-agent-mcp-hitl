"""Stands in for Keycloak in tests: it signs tokens with a key of its own.

It has the endpoints that the programs and a browser use, on a port of its own, and goes by the
rules of ``deploy/keycloak/desk-realm.json``. ``tests/integration/test_keycloak.py`` checks the real
one. Its login page takes any password.
"""

import base64
import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from functools import cache
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from loan_desk.auth.scopes import CLIENT_SCOPES, RESOURCES, ROLES, ClientId, ServerName, scopes_at
from loan_desk.loanbook.models import Actor

SECRETS = {"desk-agent": "agent-FAKEFAKEFAKE", "desk-web": "web-FAKEFAKEFAKE"}
PEOPLE = {
    "alice": ("id-of-alice", "Alice", {"analyst"}),
    "bob": ("id-of-bob", "Bob", {"approver"}),
    "dana": ("id-of-dana", "Dana", {"approver"}),
    "zoe": ("id-of-zoe", "Zoe", {"analyst", "approver"}),
}
COOKIE = "FAKE_KEYCLOAK"


class SigningKey:
    def __init__(self) -> None:
        self.id = uuid4().hex
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    @property
    def public(self) -> dict[str, Any]:
        shown = RSAAlgorithm.to_jwk(self.private.public_key(), as_dict=True)
        return {**shown, "kid": self.id, "use": "sig", "alg": "RS256"}


@dataclass
class SignIn:
    """What Keycloak remembers of a person in one browser."""

    name: str
    ends: float
    id: str = field(default_factory=lambda: uuid4().hex)


@dataclass(frozen=True)
class Grant:
    """What a code or a refresh token stands for."""

    sign_in: str
    client_id: str
    scopes: frozenset[str]
    question: dict[str, str]  # what the browser came with, for a code


class FakeKeycloak:
    def __init__(self) -> None:
        self.key = SigningKey()
        self.asked: list[str] = []  # the last part of each address
        self._reset()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                address = urlsplit(self.path)
                last = address.path.rpartition("/")[2]
                fake.asked.append(last)
                if last == "auth":
                    self._send(*fake._auth(_flat(address.query), self._cookie()))
                else:
                    self._answer(200, {"keys": [fake.key.public]})

            def do_POST(self) -> None:
                address = urlsplit(self.path)
                last = address.path.rpartition("/")[2]
                fake.asked.append(last)
                sent = _flat(self.rfile.read(int(self.headers["content-length"])).decode())
                if last == "authenticate":
                    self._send(*fake._authenticate(_flat(address.query), sent))
                    return
                basic = self.headers.get("authorization", "").removeprefix("Basic ")
                client_id, _, secret = base64.b64decode(basic).decode().partition(":")
                if SECRETS.get(client_id) != secret:
                    self._answer(401, {"error": "unauthorized_client"})
                elif last == "logout":
                    fake._logout(sent["refresh_token"])
                    self._send(204, {}, b"")
                else:
                    self._answer(*fake._token(client_id, sent))

            def _cookie(self) -> str | None:
                for part in self.headers.get("cookie", "").split("; "):
                    name, _, value = part.partition("=")
                    if name == COOKIE:
                        return value
                return None

            def _answer(self, status: int, body: dict[str, Any]) -> None:
                self._send(status, {"content-type": "application/json"}, json.dumps(body).encode())

            def _send(self, status: int, headers: dict[str, str], body: bytes) -> None:
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                if status != 204:
                    self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_port
        self.issuer = f"http://keycloak.localhost:{self.port}/realms/desk"
        self.url = f"http://127.0.0.1:{self.port}/realms/desk"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def _reset(self) -> None:
        self.token_seconds, self.sign_in_seconds = 1800, 28800
        self.has_ended = False  # every sign-in, as after 8 hours
        self.people = dict(PEOPLE)
        self.sign_ins: dict[str, SignIn] = {}
        self.codes: dict[str, Grant] = {}
        self.grants: dict[str, Grant] = {}  # by refresh token
        self.id_token_changes: dict[str, Any] = {}  # for the next ID tokens
        self.refreshes_wait = 0.0

    def reset(self) -> None:
        """As it was at the start, but with the same key."""
        self._reset()
        self.asked.clear()

    # --- What a browser sees ------------------------------------------------------------

    def _auth(self, query: dict[str, str], cookie: str | None) -> tuple[int, dict[str, str], bytes]:
        if not query["redirect_uri"].startswith("http://desk.localhost:"):
            return 400, {}, b"Invalid parameter: redirect_uri"
        wanted = set(query["scope"].split()) - {"openid"}
        if not wanted <= CLIENT_SCOPES[query["client_id"]]:
            return self._back(query, {"error": "invalid_scope"})
        if query.get("code_challenge_method") != "S256":
            return self._back(query, {"error": "invalid_request"})
        if known := self._alive(cookie):
            return self._with_code(query, known)
        action = f"{self.issuer}/login-actions/authenticate?{urlencode(query)}"
        page = (
            f'<form action="{escape(action)}" method="post"><input name="username">'
            '<input name="password" type="password">'
            '<input type="submit" value="Sign In"></form>'
        )
        return 200, {"content-type": "text/html"}, page.encode()

    def _authenticate(
        self, query: dict[str, str], sent: dict[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        name = sent["username"].casefold()
        if name not in self.people:
            return 200, {"content-type": "text/html"}, b"Invalid username or password."
        status, headers, body = self._with_code(query, sign_in := self.remember(name))
        cookie = f"{COOKIE}={sign_in.id}; Path=/realms/desk/; HttpOnly"
        return status, {**headers, "set-cookie": cookie}, body

    def remember(self, name: str) -> SignIn:
        """Somebody has given their password."""
        sign_in = SignIn(name, time.time() + self.sign_in_seconds)
        self.sign_ins[sign_in.id] = sign_in
        return sign_in

    def _with_code(
        self, query: dict[str, str], sign_in: SignIn
    ) -> tuple[int, dict[str, str], bytes]:
        code = uuid4().hex
        scopes = frozenset(query["scope"].split())
        self.codes[code] = Grant(sign_in.id, query["client_id"], scopes, query)
        return self._back(query, {"code": code, "session_state": sign_in.id})

    def _back(
        self, query: dict[str, str], said: dict[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        answer = urlencode({"state": query["state"], "iss": self.issuer, **said})
        return 302, {"location": f"{query['redirect_uri']}?{answer}"}, b""

    # --- What a program sees ------------------------------------------------------------

    def _alive(self, sign_in_id: str | None) -> SignIn | None:
        sign_in = self.sign_ins.get(sign_in_id or "")
        if self.has_ended or sign_in is None or sign_in.ends <= time.time():
            return None
        return sign_in

    def _logout(self, refresh_token: str) -> None:
        if grant := self.grants.get(refresh_token):
            self.sign_ins.pop(grant.sign_in, None)

    def _token(self, client_id: str, form: dict[str, str]) -> tuple[int, dict[str, Any]]:
        if form["grant_type"] == "authorization_code":
            grant = self.codes.pop(form["code"], None)  # works once
            if grant is None or form["redirect_uri"] != grant.question["redirect_uri"]:
                return 400, {"error": "invalid_grant"}
            digest = hashlib.sha256(form["code_verifier"].encode()).digest()
            if (
                base64.urlsafe_b64encode(digest).decode().rstrip("=")
                != (grant.question["code_challenge"])
            ):
                return 400, {"error": "invalid_grant"}
        else:
            time.sleep(self.refreshes_wait)
            grant = self.grants.get(form["refresh_token"])
        sign_in = self._alive(grant.sign_in) if grant else None
        if grant is None or sign_in is None or grant.client_id != client_id:
            return 400, {"error": "invalid_grant"}
        return self._tokens(sign_in, client_id, grant.scopes, grant.question.get("nonce"))

    def _tokens(
        self, sign_in: SignIn, client_id: str, wanted: frozenset[str], nonce: str | None
    ) -> tuple[int, dict[str, Any]]:
        if sign_in.name not in self.people:
            return 400, {"error": "invalid_grant"}
        subject, shown_name, roles = self.people[sign_in.name]
        missing = {scope for scope, role in ROLES.items() if role not in roles}
        granted = wanted - missing
        audiences = [RESOURCES[n] for n in RESOURCES if any(s.startswith(f"{n}:") for s in granted)]
        left = int(sign_in.ends - time.time())
        lasts = min(self.token_seconds, left)
        person: dict[str, Any] = {
            "sub": subject,
            "preferred_username": shown_name,
            "azp": client_id,
        }
        refresh_token = f"FAKEFAKEFAKE.refresh.{uuid4().hex}"
        self.grants[refresh_token] = Grant(sign_in.id, client_id, wanted, {})
        answer = {
            "access_token": self.sign(
                **person,
                scope=" ".join(sorted(granted)),
                aud=audiences[0] if len(audiences) == 1 else audiences,
                exp=int(time.time()) + lasts,
                jti=uuid4().hex,
            ),
            "expires_in": lasts,
            "refresh_token": refresh_token,
            "refresh_expires_in": left,
            "token_type": "Bearer",
            "session_state": sign_in.id,
            "scope": " ".join(sorted(granted)),
        }
        if "openid" in wanted and nonce:
            claims: dict[str, Any] = {**person, "typ": "ID", "aud": client_id, "nonce": nonce}
            answer["id_token"] = self.sign(**{**claims, **self.id_token_changes})
        return 200, answer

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

    def answer_for(self, name: str, client_id: ClientId, server: ServerName) -> dict[str, Any]:
        """What the token endpoint says after a sign-in, without a browser."""
        _, answer = self._tokens(self.remember(name), client_id, scopes_at(client_id, server), None)
        return answer


def _flat(query: str) -> dict[str, str]:
    return {name: values[0] for name, values in parse_qs(query).items()}


@cache
def fake_keycloak() -> FakeKeycloak:
    """The one of this test run. It goes on until the end."""
    return FakeKeycloak()
