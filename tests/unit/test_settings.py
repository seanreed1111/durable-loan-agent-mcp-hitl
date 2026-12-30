from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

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


@pytest.mark.parametrize("name", ["", "  ", "\x1b[2J", "${HOME}", "x" * 101])
def test_a_dev_user_is_a_plain_name(name: str) -> None:
    assert Settings(_env_file=None).dev_user is None
    assert Settings.model_validate({"dev_user": " Zoë O'Brien "}).dev_user == "Zoë O'Brien"
    with pytest.raises(ValidationError):
        Settings.model_validate({"dev_user": name})


def test_a_dead_worker_is_noticed_after_a_minute() -> None:
    settings = Settings(_env_file=None)
    assert (settings.worker_heartbeat_seconds, settings.worker_stalled_after_seconds) == (10, 60)
    assert settings.seconds_between_looks == 30
    assert settings.step_max_attempts == 5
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
