from pathlib import Path

import pytest
from pydantic import ValidationError

from loan_desk.settings import Settings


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


def test_typed_names_are_only_believed_if_switched_on() -> None:
    assert Settings(_env_file=None).allows_dev_identity is False
