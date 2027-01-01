from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from loan_desk.cli import format_settings_error
from loan_desk.settings import MissingSecret, Settings


def test_the_free_scripted_model_is_the_default() -> None:
    assert Settings(_env_file=None).model_source == "scripted"


def test_reads_desk_variables_from_a_dotenv_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("DESK_MODEL_SOURCE=claude\n")
    with pytest.raises(ValidationError, match="'claude' is not available yet"):
        Settings(_env_file=env_file)


def test_ignores_variables_without_the_prefix(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("MODEL_SOURCE=claude\nANTHROPIC_API_KEY=sk-ant-api03-FAKEFAKEFAKE\n")
    settings = Settings(_env_file=env_file)
    assert settings.model_source == "scripted"
    assert "FAKEFAKEFAKE" not in repr(settings)


@pytest.mark.parametrize("source", ["local", "claude", "gpt"])
def test_refuses_every_model_source_but_the_script(source: str) -> None:
    with pytest.raises(ValidationError):
        Settings.model_validate({"model_source": source})


def test_self_approval_is_off_unless_switched_on() -> None:
    assert Settings(_env_file=None).allows_self_approval is False
    assert Settings.model_validate({"allows_self_approval": "true"}).allows_self_approval is True


def test_keycloak_has_one_name_and_each_program_its_own_way_there() -> None:
    settings = Settings.model_validate({"keycloak_host": "keycloak", "keycloak_port": 9000})
    assert settings.sign_in_issuer == "http://keycloak.localhost:9000/realms/desk"
    assert settings.keycloak_url == "http://keycloak:9000/realms/desk"


def test_a_missing_secret_is_named() -> None:
    settings = Settings(_env_file=None, agent_client_secret=SecretStr("agent-FAKEFAKEFAKE"))
    assert settings.client_secret("desk-agent").get_secret_value() == "agent-FAKEFAKEFAKE"
    with pytest.raises(MissingSecret, match="DESK_WEB_CLIENT_SECRET is not set"):
        settings.client_secret("desk-web")


def test_the_spending_limits_have_defaults_and_cant_be_switched_off() -> None:
    settings = Settings(_env_file=None)
    limits = (
        settings.max_usd_per_filing,
        settings.max_usd_per_job,
        settings.max_usd_per_credit_period,
    )
    assert limits == (5, 20, 60)
    for name in ("max_usd_per_filing", "max_usd_per_job", "max_usd_per_credit_period"):
        for value in ("0", "-1", "Infinity", "NaN", ""):
            with pytest.raises(ValidationError):
                Settings.model_validate({name: value})
    for day in (0, 32):
        with pytest.raises(ValidationError):
            Settings.model_validate({"credit_period_start_day": day})


def test_each_key_is_long_enough_and_unlike_the_other() -> None:
    agent, web = "agent-tokens-key-FAKEFAKEFAKE-0001", "web-tokens-key-FAKEFAKEFAKE-000001"
    settings = Settings.model_validate({"agent_tokens_key": agent, "web_tokens_key": web})
    assert settings.tokens_key("desk-agent").get_secret_value() == agent
    assert settings.tokens_key("desk-web").get_secret_value() == web
    with pytest.raises(ValidationError, match="has to differ from DESK_AGENT_TOKENS_KEY") as same:
        Settings.model_validate({"agent_tokens_key": agent, "web_tokens_key": agent})
    with pytest.raises(ValidationError, match="at least 32") as short:
        Settings.model_validate({"agent_tokens_key": "short-FAKEFAKEFAKE"})
    for refused in (same, short):
        assert "FAKEFAKEFAKE" not in format_settings_error(refused.value)
    with pytest.raises(MissingSecret, match="DESK_WEB_TOKENS_KEY is not set"):
        Settings(_env_file=None).tokens_key("desk-web")


def test_the_desk_has_one_address() -> None:
    assert Settings(_env_file=None).desk_url == "http://desk.localhost:8000"
    assert Settings.model_validate({"api_port": 8001}).desk_url == "http://desk.localhost:8001"


def test_a_dead_worker_is_noticed_after_a_minute() -> None:
    settings = Settings(_env_file=None)
    assert (settings.worker_heartbeat_seconds, settings.worker_stalled_after_seconds) == (10, 60)
    assert settings.seconds_between_looks == 30
    assert settings.step_max_attempts == 5
    assert settings.skips_checkpoints is False
    quick = {"worker_heartbeat_seconds": 1, "worker_stalled_after_seconds": 4}
    assert Settings.model_validate(quick).seconds_between_looks == 2


@pytest.mark.parametrize(("heartbeat", "stalled"), [(10, 19), (40, 60), (10, 210), (0, 60)])
def test_a_busy_worker_isnt_taken_for_dead_nor_a_dead_one_for_busy(
    heartbeat: int, stalled: int
) -> None:
    with pytest.raises(ValidationError):
        Settings.model_validate(
            {"worker_heartbeat_seconds": heartbeat, "worker_stalled_after_seconds": stalled}
        )


def test_a_conversation_cant_be_shorter_than_claude_code_allows() -> None:
    assert Settings(_env_file=None).compact_window_tokens == 100_000
    for value in (99_999, 1_000_001, 0):
        with pytest.raises(ValidationError):
            Settings.model_validate({"compact_window_tokens": value})


def test_a_fault_needs_its_own_switch() -> None:
    settings = Settings(_env_file=None)
    assert (settings.allows_fault_injection, settings.fault_point) == (False, None)
    with pytest.raises(ValidationError, match="DESK_ALLOWS_FAULT_INJECTION=true"):
        Settings.model_validate({"fault_point": "after_proposal"})
    on = Settings.model_validate(
        {"allows_fault_injection": "true", "fault_point": "after_proposal", "fault_document_id": ""}
    )
    assert (on.fault_point, on.fault_document_id) == ("after_proposal", None)
    assert Settings.model_validate({"fault_point": ""}).fault_point is None
