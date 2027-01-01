"""Who a request is from: the browser session that its cookie belongs to.

The cookie holds a random text and nothing else. The database holds only a fingerprint of it, made
with ``DESK_WEB_TOKENS_KEY``. Every sign-in gets a new cookie, so one that somebody planted in the
browser beforehand is worth nothing afterwards.

A request that changes something also needs the session's CSRF token, in the form or in the header
``X-CSRF-Token``. The cookie alone isn't proof that the person meant it: a browser sends it along
with a form on another page, and every other program on ``localhost`` counts as the same site.
"""

import datetime as dt
import secrets
from hmac import compare_digest
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import APIKeyCookie, APIKeyHeader
from pydantic import BaseModel, ConfigDict, SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from loan_desk.auth.sealing import Fingerprint
from loan_desk.loanbook.models import Actor

SESSION_COOKIE = "desk_session"
CSRF_HEADER = "X-CSRF-Token"
CSRF_FIELD = "csrf_token"
FORMS = ("application/x-www-form-urlencoded", "multipart/form-data")

# So that the API's documentation says what a request needs.
_COOKIE_SCHEME = APIKeyCookie(name=SESSION_COOKIE, auto_error=False)
_CSRF_SCHEME = APIKeyHeader(name=CSRF_HEADER, auto_error=False)


class NotSignedIn(Exception):
    """There is no session, or it has ended."""


class NotMeant(Exception):
    """Nothing shows that the person behind this session sent this request."""


class Session(BaseModel):
    model_config = ConfigDict(frozen=True)

    session_key: str
    subject: str
    name: str
    is_analyst: bool | None
    expires_at: dt.datetime

    @property
    def person(self) -> Actor:
        return Actor(subject=self.subject, name=self.name, client_id="desk-web")


class Sessions:
    def __init__(self, engine: AsyncEngine, key: SecretStr) -> None:
        self._engine = engine
        self._keys = Fingerprint(key, "browser session")
        self._csrf = Fingerprint(key, "csrf token")

    def key_of(self, cookie: str) -> str:
        return self._keys.of(cookie)

    def csrf_token(self, cookie: str) -> str:
        """Goes with one session. It says nothing about the cookie, so it can be in a page."""
        return self._csrf.of(cookie)

    async def begin(self, person: Actor, ends: dt.datetime) -> tuple[str, Session]:
        """The new cookie, and the session that it stands for."""
        cookie = secrets.token_urlsafe(32)
        async with self._engine.begin() as conn:
            rows = await conn.execute(
                text(
                    """
                    INSERT INTO desk.web_sessions (session_key, subject, name, expires_at)
                    VALUES (:key, :subject, :name, :ends) RETURNING *
                    """
                ),
                {
                    "key": self.key_of(cookie),
                    "subject": person.subject,
                    "name": person.name,
                    "ends": ends,
                },
            )
            return cookie, Session.model_validate(dict(rows.mappings().one()))

    async def find(self, cookie: str | None) -> Session | None:
        if not cookie:
            return None
        return await self._find("session_key = :value", self.key_of(cookie))

    async def find_for(self, subject: str, session_key: str) -> Session | None:
        """A sign-in of this person to finish something with that they began in this session. If it
        has ended, their newest one will do."""
        same = await self._find("session_key = :value", session_key)
        if same is not None and same.subject == subject:
            return same
        return await self._find("subject = :value", subject)

    async def newest_of(self, name: str) -> Session | None:
        """For the commands on this computer, which have the database's password anyway."""
        return await self._find("lower(name) = lower(:value)", name)

    async def _find(self, which: str, value: str) -> Session | None:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                text(
                    f"""
                    SELECT * FROM desk.web_sessions WHERE {which} AND expires_at > now()
                    ORDER BY created_at DESC LIMIT 1
                    """
                ),
                {"value": value},
            )
            row = rows.mappings().one_or_none()
        return None if row is None else Session.model_validate(dict(row))

    async def set_analyst(self, session: Session, is_analyst: bool) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE desk.web_sessions SET is_analyst = :is_analyst WHERE session_key = :key"
                ),
                {"key": session.session_key, "is_analyst": is_analyst},
            )

    async def end(self, session: Session) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM desk.web_sessions WHERE session_key = :key"),
                {"key": session.session_key},
            )

    async def expired(self) -> list[Session]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                text("SELECT * FROM desk.web_sessions WHERE expires_at <= now()")
            )
            return [Session.model_validate(dict(row)) for row in rows.mappings()]


async def signed_in(
    request: Request,
    cookie: Annotated[str | None, Depends(_COOKIE_SCHEME)],
    csrf_token: Annotated[str | None, Depends(_CSRF_SCHEME)],
) -> Session:
    """Every endpoint but the sign-in itself depends on this. Raises NotSignedIn or NotMeant."""
    desk = request.app.state.desk
    session = await desk.session_of(cookie)
    if session is None or cookie is None:
        raise NotSignedIn(f"Sign in first, at {desk.url}")
    if request.method not in ("GET", "HEAD"):
        await _check_meant(request, desk.sessions.csrf_token(cookie), csrf_token)
    return session


async def _check_meant(request: Request, expected: str, header: str | None) -> None:
    origin = request.headers.get("origin")  # curl sends none, and a browser always does
    if origin is not None and origin != request.app.state.desk.url:
        raise NotMeant("This request comes from another page.")
    given = header
    if given is None and request.headers.get("content-type", "").startswith(FORMS):
        given = (await request.form()).get(CSRF_FIELD)
    if not isinstance(given, str) or not compare_digest(given.encode(), expected.encode()):
        raise NotMeant(
            f"This request needs the session's token, in {CSRF_HEADER}. A page that has been open "
            "since before the last sign-in has an old one: load it again."
        )


SignedIn = Annotated[Session, Depends(signed_in)]
