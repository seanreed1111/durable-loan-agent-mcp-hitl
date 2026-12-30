import pytest

from tests.support.fake_keycloak import FakeKeycloak, fake_keycloak


@pytest.fixture
def keycloak() -> FakeKeycloak:
    """The stand-in for Keycloak as it was at the start, whatever another test has changed."""
    keycloak = fake_keycloak()
    keycloak.reset()
    return keycloak
