"""Keeps sign-ins in Postgres, encrypted, for the MCP SDK's ``OAuthApp``.

There are two tables, each with a key of its own. ``agent_oauth_values`` has what the agent works
with, and the worker may read and renew it. ``web_oauth_values`` has what people in the browser do,
an approver's sign-in included, and the worker has neither the right to read it nor its key.

Several workers can renew one sign-in at once. The SDK takes care of that with
``compare_and_set``: only one of them gets to ask Keycloak, and the others use what it was given.
"""

from typing import Literal

from mcp.client.oauth import StoreKey
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from loan_desk.auth.sealing import Sealer

Table = Literal["agent_oauth_values", "web_oauth_values"]


class PostgresOAuthStore:
    """An OAuthStore of the MCP SDK."""

    def __init__(self, engine: AsyncEngine, table: Table, key: SecretStr) -> None:
        self._engine = engine
        self._table = table
        self._sealer = Sealer(key, table)

    async def get(self, key: StoreKey) -> str | None:
        async with self._engine.connect() as conn:
            value, _ = await self._read(conn, str(key))
        return value

    async def compare_and_set(
        self, key: StoreKey, expected: str | None, value: str | None, ttl: int | None
    ) -> bool:
        name = str(key)
        async with self._engine.begin() as conn:
            now, is_there = await self._read(conn, name, locking="FOR UPDATE")
            if now != expected:
                return False
            if value is None:
                await conn.execute(
                    text(f"DELETE FROM desk.{self._table} WHERE store_key = :key"), {"key": name}
                )
                return True
            # Two statements, because the worker may only renew what is there. A row that has run
            # out, or that this key doesn't open, is still a row.
            written = await conn.execute(
                text(
                    f"""
                    UPDATE desk.{self._table}
                    SET value = :value, updated_at = now(),
                        expires_at = now() + make_interval(secs => CAST(:ttl AS int))
                    WHERE store_key = :key RETURNING 1
                    """
                    if is_there
                    else f"""
                    INSERT INTO desk.{self._table} (store_key, value, expires_at)
                    VALUES (:key, :value, now() + make_interval(secs => CAST(:ttl AS int)))
                    ON CONFLICT DO NOTHING RETURNING 1
                    """
                ),
                {"key": name, "value": self._sealer.seal(value, name), "ttl": ttl},
            )
            return written.first() is not None

    async def _read(
        self, conn: AsyncConnection, name: str, locking: Literal["", "FOR UPDATE"] = ""
    ) -> tuple[str | None, bool]:
        """The value, if there is one that is still good, and whether there is a row at all."""
        rows = await conn.execute(
            text(
                f"""
                SELECT value, coalesce(expires_at > now(), true) AS is_good
                FROM desk.{self._table} WHERE store_key = :key {locking}
                """
            ),
            {"key": name},
        )
        row = rows.one_or_none()
        if row is None:
            return None, False
        return self._sealer.open(row.value, name) if row.is_good else None, True

    async def forget_expired(self) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(text(f"DELETE FROM desk.{self._table} WHERE expires_at <= now()"))
