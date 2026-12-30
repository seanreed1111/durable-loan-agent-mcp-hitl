"""All configuration, read once at start-up.

Each entry point builds one ``Settings`` and passes it down. Nothing else reads environment
variables: ruff's banned-api rule and ``tests/unit/test_no_env_access.py`` fail the build if
anything does. Tests build their own ``Settings`` with keyword arguments.
"""

from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, StringConstraints, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ModelSource = Literal["scripted", "local", "claude"]
Usd = Annotated[Decimal, Field(gt=0, max_digits=8, decimal_places=2)]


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

    dev_user: (
        Annotated[
            str,
            StringConstraints(strip_whitespace=True, max_length=100, pattern=r"^[^\W_][\w .'-]*$"),
        ]
        | None
    ) = Field(
        default=None,
        description="Who the job API takes every request to be from, until sign-in exists.",
    )

    filings_url: str = Field(
        default="http://127.0.0.1:8101/mcp",
        description="Where the job API and the worker find the filings server.",
    )
    loanbook_url: str = Field(
        default="http://127.0.0.1:8102/mcp",
        description="Where the worker finds the loan book server.",
    )

    # Only rows of the real Claude count towards these. The free runs never reach them.
    max_usd_per_filing: Usd = Decimal(5)
    max_usd_per_job: Usd = Decimal(20)
    max_usd_per_credit_period: Usd = Field(
        default=Decimal(60), description="For all jobs together, from one credit date to the next."
    )
    credit_period_start_day: int = Field(
        default=1,
        ge=1,
        le=31,
        description="The day of the month, in UTC. In a shorter month it is the last day.",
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
    api_db_password: SecretStr | None = Field(
        default=None,
        description="For desk_api, which keeps the jobs and can't touch the loan book.",
    )
    worker_db_password: SecretStr | None = Field(
        default=None,
        description="For desk_worker, which runs the jobs and can't touch the loan book.",
    )

    @field_validator("model_source")
    @classmethod
    def _only_the_free_script_for_now(cls, value: ModelSource) -> ModelSource:
        """Phase 14 lifts this, once real runs have spending limits and a typed confirmation."""
        if value != "scripted":
            raise ValueError(f"'{value}' is not available yet; use 'scripted'")
        return value
