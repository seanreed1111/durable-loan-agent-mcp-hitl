import datetime as dt
import stat
from pathlib import Path

import jwt
import pytest

from loan_desk.auth.file_token_source import saved_sign_ins, sign_in_file
from loan_desk.auth.scopes import RESOURCES
from loan_desk.auth.verifier import KeycloakUnreachable
from loan_desk.ports import SignInNeeded
from loan_desk.settings import Settings
from tests.contracts import check_token_source
from tests.support import ALICE, DANA
from tests.support.fake_keycloak import SECRETS, FakeKeycloak
from tests.support.tokens import SignedIn


@pytest.fixture
def settings(keycloak: FakeKeycloak, tmp_path: Path) -> Settings:
    for name, client in (("alice", "desk-agent"), ("bob", "desk-agent"), ("dana", "desk-web")):
        keycloak.save_sign_in(tmp_path, name, client)
    return Settings.model_validate(
        {
            "keycloak_port": keycloak.port,
            "agent_client_secret": SECRETS["desk-agent"],
            "web_client_secret": SECRETS["desk-web"],
            "sign_in_folder": tmp_path,
        }
    )


async def test_both_sources_keep_the_promises_of_a_token_source(settings: Settings) -> None:
    await check_token_source(SignedIn(ALICE), ALICE)
    await check_token_source(saved_sign_ins(settings, "desk-agent")("Alice"), ALICE)
    await check_token_source(saved_sign_ins(settings, "desk-web")("dana"), DANA)


async def test_a_token_is_for_one_server_and_is_used_until_it_is_too_old(
    settings: Settings, keycloak: FakeKeycloak
) -> None:
    source = saved_sign_ins(settings, "desk-agent")("alice")
    first = await source.token("loanbook")
    assert await source.token("loanbook", good_for=dt.timedelta(minutes=21)) == first
    assert keycloak.asked.count("token") == 1
    claims = jwt.decode(first.value.get_secret_value(), options={"verify_signature": False})
    assert claims["aud"] == RESOURCES["loanbook"]
    assert claims["scope"] == "loanbook:propose loanbook:read"
    assert "ey" not in repr(first)

    with pytest.raises(SignInNeeded, match="is almost over"):
        await source.token("loanbook", good_for=dt.timedelta(minutes=31))
    keycloak.token_seconds = 60 * 60
    longer = await source.token("loanbook", good_for=dt.timedelta(minutes=31))
    assert longer.expires_at > first.expires_at


async def test_an_ended_sign_in_goes_on_after_a_new_one(
    settings: Settings, keycloak: FakeKeycloak
) -> None:
    source = saved_sign_ins(settings, "desk-agent")("alice")
    await source.token("filings")
    keycloak.has_ended = True
    with pytest.raises(SignInNeeded, match=r"The sign-in of alice has ended\. Sign in again: uv"):
        await source.token("loanbook")
    keycloak.has_ended = False
    file = sign_in_file(settings.sign_in_folder, "desk-agent", "alice")
    file.write_text(file.read_text().replace('"FAKE', ' "FAKE'))  # the same one, written again
    await source.token("loanbook")
    before = keycloak.asked.count("token")
    file.write_text('{"refresh_token": "FAKEFAKEFAKE.desk-agent.nobody"}')
    with pytest.raises(SignInNeeded, match="has ended"):  # it doesn't go on with the old tokens
        await source.token("filings")
    assert keycloak.asked.count("token") == before + 1


async def test_what_is_wrong_is_said(settings: Settings) -> None:
    agent = saved_sign_ins(settings, "desk-agent")
    with pytest.raises(SignInNeeded, match="carol isn't signed in for desk-agent"):
        await agent("carol").token("filings")
    with pytest.raises(SignInNeeded, match="alice isn't signed in for desk-web"):
        await saved_sign_ins(settings, "desk-web")("alice").token("filings")
    with pytest.raises(SignInNeeded, match=r"bob can't have loanbook:propose: .* role analyst"):
        await agent("bob").token("loanbook")

    file = sign_in_file(settings.sign_in_folder, "desk-agent", "alice")
    kept = file.read_text()
    for broken in ("", "{}", '["FAKEFAKEFAKE"]'):
        file.write_text(broken)
        with pytest.raises(SignInNeeded, match="can't be read") as problem:
            await agent("alice").token("filings")
        assert "FAKEFAKEFAKE" not in str(problem.value)
    file.write_text(kept.replace("alice", "bob"))
    with pytest.raises(SignInNeeded, match="The sign-in kept for alice is of Bob"):
        await agent("alice").token("filings")
    file.write_text(kept)

    wrong = settings.model_copy(update={"agent_client_secret": settings.web_client_secret})
    with pytest.raises(SignInNeeded, match=r"Is its secret in \.env the one"):
        await saved_sign_ins(wrong, "desk-agent")("alice").token("filings")
    away = settings.model_copy(update={"keycloak_port": 9})
    with pytest.raises(KeycloakUnreachable, match="doesn't answer"):
        await saved_sign_ins(away, "desk-agent")("alice").token("filings")


@pytest.mark.parametrize(
    "name", ["", ".", "..", "../desk-web/dana", "/etc/passwd", ".alice", "a\0"]
)
def test_a_name_cant_lead_out_of_the_folder(name: str, tmp_path: Path) -> None:
    with pytest.raises(SignInNeeded, match="can't be a user name"):
        sign_in_file(tmp_path, "desk-agent", name)


def test_only_the_workers_folder_can_be_read_by_another_user(settings: Settings) -> None:
    """In Compose the workers run as another user and see only the folder of the agent."""

    def rights(path: Path) -> int:
        return stat.S_IMODE(path.stat().st_mode)

    folder = settings.sign_in_folder
    assert rights(folder) == 0o700  # so nobody else on this computer gets any further
    assert rights(folder / "desk-agent") == 0o755
    assert rights(folder / "desk-agent" / "alice.json") == 0o644
    assert rights(folder / "desk-web") == 0o700
    assert rights(folder / "desk-web" / "dana.json") == 0o600
