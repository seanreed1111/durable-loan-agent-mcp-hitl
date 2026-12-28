"""All configuration, read once at start-up.

Each entry point builds one ``Settings`` and passes it down. Nothing else reads environment
variables: ruff's banned-api rule and ``tests/unit/test_no_env_access.py`` fail the build if
anything does. Tests build their own ``Settings`` with keyword arguments.
"""

from typing import Literal

from pydantic import Field, field_validator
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

    @field_validator("model_source")
    @classmethod
    def _only_the_free_script_for_now(cls, value: ModelSource) -> ModelSource:
        """Phase 14 lifts this, once real runs have spending limits and a typed confirmation."""
        if value != "scripted":
            raise ValueError(f"'{value}' is not available yet; use 'scripted'")
        return value
