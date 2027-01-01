from collections.abc import Generator

import httpx2
import pytest

from tests.e2e.stack import client_of


@pytest.fixture
def client() -> Generator[httpx2.Client]:
    with client_of("alice") as client:
        yield client
