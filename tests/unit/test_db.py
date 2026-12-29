import pytest

from loan_desk.db import MissingPassword, database_url
from loan_desk.settings import Settings


def test_the_password_isnt_in_the_printed_url_or_settings() -> None:
    settings = Settings.model_validate({"loanbook_db_password": "p@ss/FAKEFAKEFAKE"})
    url = database_url(settings, "loanbook_app")
    assert url.password == "p@ss/FAKEFAKEFAKE"
    assert "FAKEFAKEFAKE" not in f"{url} {url!r} {settings!r}"


@pytest.mark.parametrize("value", [None, ""])
def test_a_missing_password_is_named(value: str | None) -> None:
    settings = Settings.model_validate({"owner_db_password": value})
    with pytest.raises(MissingPassword, match="DESK_OWNER_DB_PASSWORD"):
        database_url(settings, "desk_owner")
