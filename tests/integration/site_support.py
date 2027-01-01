"""The desk as it runs, with both servers and a stand-in for Keycloak, for tests in a browser."""

from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from pydantic import SecretStr

from loan_desk.agent.options import ModelConnection, ServerUrls
from loan_desk.agent.runner import SdkAgentRunner
from loan_desk.agent.scripted import ScriptedModel
from loan_desk.agent.scripted_api import ScriptedApi
from loan_desk.api.app import serve_api
from loan_desk.auth.oauth_apps import sign_ins_of
from loan_desk.mcp_client import McpJobBook
from loan_desk.settings import Settings
from tests.integration.agent_support import COMPACT_WINDOW, FAKE_KEY
from tests.integration.conftest import Desk
from tests.integration.job_support import open_job_desk
from tests.support import ALICE, both_scripts, free_port
from tests.support.browser import Browser
from tests.support.desk_sign_in import sign_in_at_the_desk

PASSWORD = SecretStr("FAKEFAKEFAKE")


class Site:
    """The running desk, and as many browsers as a test wants."""

    def __init__(self, settings: Settings, desk: Desk, stack: AsyncExitStack) -> None:
        self.settings = settings
        self.desk = desk
        self._stack = stack

    async def browser(self, person: str | None = None) -> Browser:
        browser = await self._stack.enter_async_context(Browser.for_desk(self.settings))
        if person:
            await sign_in_at_the_desk(browser, self.settings, person, password=PASSWORD)
        return browser

    @asynccontextmanager
    async def with_other(self, **changes: object) -> AsyncGenerator["Site"]:
        """The same people and database, at a desk with other settings."""
        settings = self.settings.model_copy(update={"api_port": free_port(), **changes})
        async with serve_api(settings, settings.api_port):
            yield Site(settings, self.desk, self._stack)

    async def kept(self) -> dict[str, int]:
        """How many there are of each. The SDK also remembers for 20 minutes that a sign-in is done
        with, which isn't counted."""
        return {
            "sessions": await self.desk.count("desk.web_sessions"),
            "web tokens": await self.desk.count("desk.web_oauth_values WHERE store_key ~ 'tokens'"),
            "agent tokens": await self.desk.count(
                "desk.agent_oauth_values WHERE store_key ~ 'tokens'"
            ),
        }

    async def work(self, servers: ServerUrls, folder: Path) -> None:
        """A worker does all that is in the queue, with Alice's sign-in and the real agent loop."""
        with ScriptedApi(ScriptedModel(*both_scripts())) as api:
            async with open_job_desk(self.desk) as jobs:
                sign_ins = sign_ins_of(self.settings, "desk-agent", jobs.worker_engine).of
                model = ModelConnection(base_url=api.url, api_key=FAKE_KEY)
                jobs.agent = SdkAgentRunner(
                    model,
                    servers,
                    sign_ins,
                    working_folder=folder / "agent",
                    compact_window=COMPACT_WINDOW,
                )
                jobs.book = McpJobBook(servers.loan_book, sign_ins(ALICE))
                await jobs.work()


@asynccontextmanager
async def open_site(desk: Desk, servers: ServerUrls) -> AsyncGenerator[Site]:
    settings = desk.settings.model_copy(
        update={
            "api_port": free_port(),
            "filings_url": servers.filings,
            "loanbook_url": servers.loan_book,
        }
    )
    async with AsyncExitStack() as stack:
        site = Site(settings, desk, stack)
        async with serve_api(settings, settings.api_port) as address:
            assert settings.desk_url == address.replace("127.0.0.1", "desk.localhost")
            yield site
