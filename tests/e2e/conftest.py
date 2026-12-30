from collections.abc import Generator

import httpx2
import pytest

from tests.e2e.stack import API


@pytest.fixture
def client() -> Generator[httpx2.Client]:
    with httpx2.Client(base_url=API, trust_env=False, timeout=10) as client:
        yield client
