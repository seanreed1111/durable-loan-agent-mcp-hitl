"""All configuration, read once at start-up.

Each entry point builds one ``Settings`` and passes it down. Nothing else reads environment
variables: ruff's banned-api rule and ``tests/unit/test_no_env_access.py`` fail the build if
anything does. Tests build their own ``Settings`` with keyword arguments.
"""

import datetime as dt
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from loan_desk.auth.scopes import ClientId

ModelSource = Literal["scripted", "local", "claude"]
FaultPoint = Literal[
    "before_proposal",
    "after_proposal",
    "before_checkpoint",
    "between_filings",
    "after_note",
    "during_compaction",
    "during_first_look",
    "after_question",
    "after_decision",
    "after_answer",
]
Effort = Literal["low", "medium", "high", "xhigh", "max"]
ModelName = Annotated[str, Field(pattern=r"^claude-[a-z0-9-]{1,80}$")]
Usd = Annotated[Decimal, Field(gt=0, max_digits=8, decimal_places=2)]
TokensKey = Annotated[SecretStr, Field(min_length=32)]

DESK_NAME = "desk.localhost"  # browsers take every name under localhost to be this computer
LOOKS_FOR_LOST_JOBS_EVERY_SECONDS = 30  # at most, see seconds_between_looks
_MUST_BE_BACK_WITHIN_SECONDS = 240


class MissingSecret(Exception):
    """A program needs a secret that isn't set."""


def _present(name: str, secret: SecretStr | None) -> SecretStr:
    if secret is None:
        raise MissingSecret(f"{name} is not set. Copy the line from .env.example to .env.")
    return secret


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
    approval_ttl_hours: int = Field(
        default=72,
        ge=1,
        le=24 * 365,
        description="How long a proposal waits for a decision before an approver has to renew it.",
    )

    agent_folder: Path = Field(
        default=Path.home() / ".cache" / "loan-desk" / "agent",
        description="An empty folder that the agent runs in. It can't read or write files.",
    )
    compact_window_tokens: int = Field(
        default=100_000,
        ge=100_000,  # Claude Code takes nothing lower
        le=1_000_000,
        description="How much of the model's memory one conversation of the agent may fill, with "
        "about 33,000 tokens to spare. Then a summary takes the place of the older part.",
    )

    # With routing, a cheaper model goes through long filings first. agent/router.py has the rules.
    uses_model_routing: bool = Field(
        default=False,
        description="Has a cheaper model look for passages that matter in a long filing. The main "
        "model reads those, and still decides everything.",
    )
    screen_model: ModelName = Field(
        default="claude-haiku-5-5", description="The model for the first look at a long filing."
    )
    screen_effort: Effort = "low"
    redo_effort: Effort = Field(
        default="high",
        description="For what has to be done again, after a rejection for example. Only with "
        "routing on. The main model does it.",
    )
    screen_min_tokens: int = Field(
        default=8_000, ge=1, description="From what length on a filing gets a first look."
    )
    screen_stop_tokens: int = Field(
        default=90_000,
        ge=40_000,  # it needs room for the instructions, the tools and one part of the filing
        le=150_000,  # Claude Code would sum up the conversation from about 167,000 on
        description="How much one session of a first look may take in. A longer filing is split "
        "over several. The default model costs five times as much beyond 100,000.",
    )

    # Keycloak signs people in. Its name for itself is fixed, because every token carries it. Where
    # a program finds it differs: on this computer, or by its name in Compose.
    keycloak_host: str = Field(
        default="127.0.0.1", description="Where this program reaches Keycloak."
    )
    keycloak_port: int = Field(default=8080, ge=1, le=65535)
    agent_client_secret: SecretStr | None = Field(
        default=None,
        description="Proves to Keycloak that a request is from the agent's program, desk-agent.",
    )
    web_client_secret: SecretStr | None = Field(
        default=None,
        description="The same for desk-web, which a person decides with. The worker never has it.",
    )
    demo_password: SecretStr | None = Field(
        default=None, description="Of the two demo people in the local Keycloak, alice and bob."
    )

    # Sign-ins are kept in the database, encrypted with these. Whoever has only the database, or
    # only a copy of it, can't use them.
    agent_tokens_key: TokensKey | None = Field(
        default=None, description="For the sign-ins that the agent works with."
    )
    web_tokens_key: TokensKey | None = Field(
        default=None,
        description="For those of people in the browser. The worker never has it.",
    )
    api_port: int = Field(
        default=8000,
        ge=1,
        le=65535,
        description="Where a browser finds the job API and its pages, on this computer.",
    )

    filings_url: str = Field(
        default="http://127.0.0.1:8101/mcp",
        description="Where the job API and the worker find the filings server.",
    )
    loanbook_url: str = Field(
        default="http://127.0.0.1:8102/mcp",
        description="Where the job API and the worker find the loan book server.",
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

    # A worker that is killed can't say so. It is taken for dead once it has been silent for long
    # enough, and then another worker takes its job.
    worker_heartbeat_seconds: int = Field(
        default=10, ge=1, description="How often a worker shows that it is alive."
    )
    worker_stalled_after_seconds: int = Field(
        default=60, description="After how much silence another worker takes over its job."
    )
    step_max_attempts: int = Field(
        default=5, ge=1, description="Tries at one filing before the job fails."
    )

    # For the kill benchmark, which measures what the checkpoints are worth.
    skips_checkpoints: bool = Field(
        default=False,
        description="Has every run of a job begin again at the first filing, with nothing of what "
        "an earlier run has done. What a person has decided or answered stays. Tries stay counted.",
    )

    # For the tests that kill a worker or the job API. A fault holds it at one point, so the kill
    # hits there.
    allows_fault_injection: bool = Field(
        default=False, description="Lets a fault fire. Without it, the settings refuse one."
    )
    fault_point: FaultPoint | None = Field(
        default=None,
        description="Where a job's first run is held, for a test to kill it there. The job API has "
        "two such points: after_decision and after_answer.",
    )
    fault_document_id: str | None = Field(
        default=None, description="At which filing. By default the first one that gets there."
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

    @field_validator("fault_point", "fault_document_id", mode="before")
    @classmethod
    def _empty_is_none(cls, value: object) -> object:
        """Compose passes a variable that isn't set as an empty text."""
        return None if value == "" else value

    @field_validator("fault_point")
    @classmethod
    def _only_where_faults_are_allowed(
        cls, value: FaultPoint | None, info: ValidationInfo
    ) -> FaultPoint | None:
        if value and not info.data.get("allows_fault_injection"):
            raise ValueError("only works with DESK_ALLOWS_FAULT_INJECTION=true, in a test")
        return value

    @field_validator("worker_stalled_after_seconds")
    @classmethod
    def _notices_a_dead_worker_in_time(cls, value: int, info: ValidationInfo) -> int:
        """Not so soon that a busy worker looks dead, and not so late that the model's five-minute
        prompt cache is gone when the next worker resumes the conversation."""
        heartbeat = info.data.get("worker_heartbeat_seconds", 1)
        latest = _MUST_BE_BACK_WITHIN_SECONDS - LOOKS_FOR_LOST_JOBS_EVERY_SECONDS
        if not 2 * heartbeat <= value < latest:
            raise ValueError(
                f"has to be at least twice DESK_WORKER_HEARTBEAT_SECONDS ({heartbeat}), "
                f"and less than {latest}"
            )
        return value

    @field_validator("web_tokens_key")
    @classmethod
    def _has_a_key_of_its_own(
        cls, value: SecretStr | None, info: ValidationInfo
    ) -> SecretStr | None:
        if value is not None and value == info.data.get("agent_tokens_key"):
            raise ValueError("has to differ from DESK_AGENT_TOKENS_KEY, which the worker has")
        return value

    @property
    def approval_ttl(self) -> dt.timedelta:
        return dt.timedelta(hours=self.approval_ttl_hours)

    @property
    def desk_url(self) -> str:
        """The one address at which people sign in. Keycloak sends them back to no other."""
        return f"http://{DESK_NAME}:{self.api_port}"

    @property
    def sign_in_issuer(self) -> str:
        """Keycloak's name for itself, which is in every token. Compose gives it to Keycloak too."""
        return f"http://keycloak.localhost:{self.keycloak_port}/realms/desk"

    @property
    def keycloak_url(self) -> str:
        """Where this program finds Keycloak."""
        return f"http://{self.keycloak_host}:{self.keycloak_port}/realms/desk"

    def client_secret(self, client_id: ClientId) -> SecretStr:
        name, secret = {
            "desk-agent": ("DESK_AGENT_CLIENT_SECRET", self.agent_client_secret),
            "desk-web": ("DESK_WEB_CLIENT_SECRET", self.web_client_secret),
        }[client_id]
        return _present(name, secret)

    def tokens_key(self, client_id: ClientId) -> SecretStr:
        """What a program's sign-ins are encrypted with."""
        if client_id == "desk-agent":
            return _present("DESK_AGENT_TOKENS_KEY", self.agent_tokens_key)
        return _present("DESK_WEB_TOKENS_KEY", self.web_tokens_key)

    @property
    def seconds_between_looks(self) -> float:
        """How often a worker looks for jobs that a dead one has left."""
        return min(LOOKS_FOR_LOST_JOBS_EVERY_SECONDS, self.worker_stalled_after_seconds / 2)
