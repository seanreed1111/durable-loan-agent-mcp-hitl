"""All configuration, read once at start-up.

Each entry point builds one ``Settings`` and passes it down. Nothing else reads environment
variables: ruff's banned-api rule and ``tests/unit/test_no_env_access.py`` fail the build if
anything does. Tests build their own ``Settings`` with keyword arguments.
"""

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ModelSource = Literal["scripted", "local", "claude"]


class Settings(BaseSettings):
    """Typed config from ``DESK_*`` variables and an optional ``.env`` file."""

    model_config = SettingsConfigDict(
        env_prefix="DESK_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    model_source: ModelSource = Field(
        default="scripted",
        description="What plays the model: a free script, a local model, or Claude (billed).",
    )
    allows_self_approval: bool = Field(
        default=False,
        description="Lets the person whose job proposed a change also approve it.",
    )

    agent_folder: Path = Field(
        default=Path.home() / ".cache" / "loan-desk" / "agent",
        description="An empty folder that the agent runs in. It can't read or write files.",
    )
    allows_dev_identity: bool = Field(
        default=False,
        description="Lets the MCP servers believe the name in a header, until sign-in exists.",
    )

    db_host: str = "127.0.0.1"
    db_port: int = Field(default=5433, description="Not 5432, which is often taken already.")
    db_name: str = "desk"
    owner_db_password: SecretStr | None = Field(
        default=None,
        description="For desk_owner, which runs migrations and seeds loans. No service uses it.",
    )
    loanbook_db_password: SecretStr | None = Field(
        default=None,
        description="For loanbook_app, the only role that can write loan terms.",
    )
    filings_db_password: SecretStr | None = Field(
        default=None,
        description="For filings_app, which can read filings and nothing else.",
    )

    @field_validator("model_source")
    @classmethod
    def _only_the_free_script_for_now(cls, value: ModelSource) -> ModelSource:
        """Phase 14 lifts this, once real runs have spending limits and a typed confirmation."""
        if value != "scripted":
            raise ValueError(f"'{value}' is not available yet; use 'scripted'")
        return value
