"""Every tool call at the two servers leaves one row in the audit log, or else gets no answer."""

import asyncio
import contextlib
import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx2
import jwt
import pytest
from sqlalchemy import text

from loan_desk.agent.options import ServerUrls
from loan_desk.agent.scripted import ScriptedModel, read_script
from loan_desk.agent.scripted_api import ScriptedApi
from loan_desk.audit.log import Event, PostgresAuditLog, append, fingerprint
from loan_desk.audit.verify import check_log
from loan_desk.auth.scopes import CLIENT_SCOPES, RESOURCES, TOOL_SCOPES, ServerName
from loan_desk.db import open_engine
from loan_desk.mcp_client import connect, request_headers
from loan_desk.mcp_servers import identity
from tests.contracts import check_audit_log
from tests.integration.agent_support import options_for, run
from tests.integration.conftest import Desk, decision_on
from tests.integration.test_access import ACCEPT, EVERY_SCOPE, ask, question, url_of
from tests.integration.test_mcp_servers import AGREEMENT, MATURITY, Caller
from tests.support import ALICE, DANA, LOAN, TINY_LOAN_SCRIPT
from tests.support.fake_keycloak import FakeKeycloak
from tests.support.tokens import tokens_of

pytestmark = pytest.mark.integration


class Log:
    """The rows that were added since this was last asked."""

    def __init__(self, desk: Desk) -> None:
        self._desk = desk
        self._seen = 0

    async def new(self) -> Sequence[Mapping[str, Any]]:
        rows = await self._desk.rows(
            "SELECT * FROM audit.events WHERE event_id > :seen ORDER BY event_id", seen=self._seen
        )
        self._seen = max([self._seen, *(row["event_id"] for row in rows)])
        return rows

    async def one(self) -> Mapping[str, Any]:
        """Waits for it: somebody who has hung up gets no answer that comes after it."""
        async with asyncio.timeout(5):
            while not (rows := await self.new()):  # noqa: ASYNC110
                await asyncio.sleep(0.02)
        (row,) = rows
        return row


@pytest.fixture
async def log(desk: Desk) -> Log:
    log = Log(desk)
    assert [row["tool"] for row in await log.new()] == ["seed_loan", "load_filings"]
    return log


def _named(tool: str) -> dict[str, str]:
    return {"Mcp-Method": "tools/call", "Mcp-Name": tool}


# --- Every tool, every way it can end ---------------------------------------------------


@pytest.mark.parametrize("client_id", CLIENT_SCOPES)
@pytest.mark.parametrize("server", RESOURCES)
async def test_every_tool_leaves_a_row_whether_it_runs_or_not(
    servers: ServerUrls, log: Log, keycloak: FakeKeycloak, server: ServerName, client_id: str
) -> None:
    """In all three ways that a call is asked for: as an old client does, as one of today does, and
    with a token that isn't even good for reading."""
    url, job = url_of(servers, server), uuid4()
    good = keycloak.sign(aud=RESOURCES[server], azp=client_id, scope=" ".join(EVERY_SCOPE))
    useless = keycloak.sign(aud=RESOURCES[server], azp=client_id, scope="openid")
    async with httpx2.AsyncClient(trust_env=False) as http:
        for tool, needed in TOOL_SCOPES[server].items():
            may = needed in CLIENT_SCOPES[client_id]
            arguments = {"loan_id": LOAN, "made_up": tool}
            for token, more, expected in (
                (good, {}, "error" if may else "denied"),  # arguments are missing, so none runs
                (good, _named(tool), "error" if may else "denied"),
                (useless, {}, "denied"),
                (useless, _named(tool), "denied"),
            ):
                asked = question("tools/call", name=tool, arguments=arguments)
                asked["params"]["_meta"] = {"claudecode/toolUseId": "toolu_x"}
                await http.post(
                    url,
                    json=asked,
                    headers={
                        **ACCEPT,
                        **more,
                        "Authorization": f"Bearer {token}",
                        "X-Desk-Job": str(job),
                    },
                )
                row = await log.one()
                if tool in ("list_filings", "get_change_sets", "list_term_definitions") and (
                    expected == "error"
                ):
                    expected = "ok"  # these need no more than the loan
                assert (row["tool"], row["outcome"]) == (tool, expected), (more, token == good)
                assert (row["server"], row["client_id"]) == (server, client_id)
                assert row["actor_sub"] == _subject(token)
                assert (row["job_id"], row["tool_use_id"]) == (job, "toolu_x")
                # These two don't take a loan. If one of them gets the call, the row leaves it out.
                takes_none = tool in ("decide_change_set", "renew_change_set")
                assert row["subject_ids"] in ([{"loan_id": LOAN}] + [{}] * takes_none)
                assert row["arguments_sha256"] == fingerprint(arguments)


def _subject(token: str) -> str:
    return jwt.decode(token, options={"verify_signature": False})["sub"]


async def test_each_call_of_a_job_has_one_row_and_says_how_it_ended(
    desk: Desk, servers: ServerUrls, log: Log
) -> None:
    alice = Caller(servers, "loanbook", ALICE, desk.job_id)
    await alice("propose_changes", **AGREEMENT, lines=[MATURITY])
    saved = await log.one()
    assert (saved["tool"], saved["outcome"], saved["job_id"]) == (
        "propose_changes",
        "ok",
        desk.job_id,
    )
    assert len(saved["subject_ids"]["change_ids"]) == 1
    assert saved["arguments_sha256"] == fingerprint({**AGREEMENT, "lines": [MATURITY]})

    await alice("propose_changes", **AGREEMENT, lines=[MATURITY])  # again, which changes nothing
    again = await log.one()
    assert (again["outcome"], again["subject_ids"]) == (
        "ok",
        {**AGREEMENT, "change_set_id": saved["subject_ids"]["change_set_id"]},
    )
    assert again["arguments_sha256"] == saved["arguments_sha256"]

    wrong = {**MATURITY, "source_quote": "These words are in no filing."}
    await alice.error("propose_changes", **AGREEMENT, lines=[wrong])
    refused = await log.one()
    assert (refused["outcome"], refused["subject_ids"]["refusal"]) == ("refused", "quote_not_found")

    await alice.error("propose_changes", **AGREEMENT, lines=[{**MATURITY, "facility_id": "?"}])
    assert (await log.one())["outcome"] == "error"

    await alice("submit_change_set", **AGREEMENT)
    assert (await log.one())["outcome"] == "ok"
    (pending,) = await desk.loan_book.get_change_sets(LOAN, status="pending")
    decision = decision_on(pending).model_dump(mode="json")

    with pytest.raises(BaseExceptionGroup):  # a client of today gets a 403
        await alice.error("decide_change_set", decision=decision)
    denied = await log.one()
    assert (denied["tool"], denied["outcome"]) == ("decide_change_set", "denied")
    assert denied["actor_name"] == "Alice"

    dana = Caller(servers, "loanbook", DANA)
    for changes in ("lines", None):
        await dana("decide_change_set", decision=decision)
        row = await log.one()
        assert (row["outcome"], row["actor_name"]) == ("ok", "Dana")
        assert row["job_id"] == desk.job_id  # she doesn't say it, the loan book knows
        assert ("lines" in row["subject_ids"]) is bool(changes)  # only the first one wrote
        assert row["subject_ids"]["change_set_id"] == decision["change_set_id"]


async def test_a_section_that_was_read_is_in_the_log(servers: ServerUrls, log: Log) -> None:
    alice = Caller(servers, "filings", ALICE)
    read = {"loan_id": LOAN, "document_id": "credit-agreement", "section_id": "1.1"}
    await alice("read_section", **read, view="redline")
    row = await log.one()
    assert (row["server"], row["tool"], row["outcome"]) == ("filings", "read_section", "ok")
    assert row["subject_ids"] == read  # the whole of the arguments is only in the fingerprint


async def test_the_log_has_the_models_own_name_for_each_call(
    desk: Desk, servers: ServerUrls, log: Log, tmp_path: Path
) -> None:
    """So a row leads to the place in the transcript, and the fingerprint fits what stands there."""
    prompt = f"Loan: {LOAN}\nFiling: credit-agreement\nDated: 2024-01-16"
    with ScriptedApi(ScriptedModel(read_script(TINY_LOAN_SCRIPT))) as api:
        await run(options_for(api.url, servers, tmp_path, job_id=desk.job_id), prompt)
    asked = [
        (block["id"], block["name"].split("__")[1:], block["input"])
        for message in api.requests[-1]["messages"]
        if message["role"] == "assistant"
        for block in message["content"]
        if block["type"] == "tool_use" and not block["name"].startswith("mcp__job__")
    ]
    rows = await log.new()
    assert len(asked) > 4
    assert [(r["tool_use_id"], [r["server"], r["tool"]]) for r in rows] == [
        (use_id, name) for use_id, name, _ in asked
    ]
    assert [r["arguments_sha256"] for r in rows] == [fingerprint(given) for *_, given in asked]
    assert {(r["actor_name"], r["client_id"], r["job_id"]) for r in rows} == {
        ("Alice", "desk-agent", desk.job_id)
    }


# --- Calls that no tool gets ------------------------------------------------------------


async def test_a_call_that_makes_no_sense_is_in_the_log_too(
    desk: Desk, servers: ServerUrls, log: Log
) -> None:
    token = tokens_of(ALICE)["loanbook"].value.get_secret_value()
    decide = question("tools/call", name="decide_change_set", arguments={})
    modern = {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call"}
    long_name = "x" * 5000
    async with httpx2.AsyncClient(trust_env=False) as http:
        for why, body, headers, expected in (
            # It says one thing in the header and asks for another.
            ("mismatch", decide, {**modern, "Mcp-Name": "get_terms"}, "decide_change_set"),
            ("no arguments", question("tools/call", name="get_terms", arguments=7), {}, None),
            ("no name", question("tools/call"), {}, "(no name)"),
            ("no id", {"jsonrpc": "2.0", "method": "tools/call", "params": {}}, {}, "(no name)"),
            ("several", [decide, decide], {}, "decide_change_set"),
            ("unknown", question("tools/call", name="approve_all", arguments={}), {}, None),
            ("long", question("tools/call", name=long_name, arguments={}), {}, "x" * 200),
            ("a NUL", question("tools/call", name="a\0b", arguments={}), {}, "a\ufffdb"),
        ):
            await http.post(
                servers.loan_book,
                json=body,
                headers={**ACCEPT, **headers, "Authorization": f"Bearer {token}"},
            )
            row = await log.one()
            assert row["outcome"] in ("error", "denied"), why
            if expected:
                assert row["tool"] == expected, why
            assert row["actor_name"] == "Alice"
    assert await desk.count("loanbook.change_sets") == 0


async def test_a_caller_cant_choose_the_ids_in_the_row(
    desk: Desk, servers: ServerUrls, log: Log
) -> None:
    agreement, *_ = await desk.run_agent()
    await log.new()
    made_up, decision = str(uuid4()), decision_on(agreement).model_dump(mode="json")
    alice, dana = Caller(servers, "loanbook", ALICE), Caller(servers, "loanbook", DANA)
    await alice("get_change_sets", loan_id=LOAN, change_set_id=made_up)  # not one of its arguments
    assert (await log.one())["subject_ids"] == {"loan_id": LOAN}
    for _ in range(2):  # the second one is a repeat, and then the server writes the row
        await dana("decide_change_set", decision=decision, change_set_id=made_up, loan_id="other")
        ids = (await log.one())["subject_ids"]
        assert ids["change_set_id"] == decision["change_set_id"]
        assert ids["loan_id"] == LOAN


async def test_a_request_that_cant_be_read_is_in_the_log(servers: ServerUrls, log: Log) -> None:
    """It may have been meant as a call, and its header may have said for which tool."""
    token = tokens_of(ALICE)["loanbook"].value.get_secret_value()
    ping = json.dumps(question("ping")).encode()
    async with httpx2.AsyncClient(trust_env=False) as http:
        for body in (b"", b"{nope", b'"\xff"', b"[" * 100_000, b" " * (5 * 1024 * 1024)):
            for headers, expected in (
                ({}, ("(unreadable)", "error")),
                (_named("decide_change_set"), ("decide_change_set", "denied")),
                (_named("get_terms"), ("get_terms", "error")),
                ({"Mcp-Method": "tools/call"}, ("(no name)", "error")),
            ):
                sent = {**ACCEPT, **headers, "Authorization": f"Bearer {token}"}
                answer = await http.post(servers.loan_book, content=body, headers=sent)
                assert answer.status_code >= 400
                row = await log.one()
                assert (row["tool"], row["outcome"]) == expected, (body[:9], headers)
                assert row["actor_name"] == "Alice"
                if len(body) < 1_000_000:  # of a longer one it is the hash of the beginning
                    assert row["arguments_sha256"] == hashlib.sha256(body).hexdigest()
        # The header says that it is a call, and the request itself is something else.
        sent = {**ACCEPT, **_named("decide_change_set"), "Authorization": f"Bearer {token}"}
        assert (await http.post(servers.loan_book, content=ping, headers=sent)).status_code == 403
        assert (await log.one())["tool"] == "decide_change_set"


async def test_a_refusal_doesnt_wait_for_good_for_the_rest_of_the_request(
    servers: ServerUrls, log: Log, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(identity, "_WAITS_FOR_THE_REST", 0.2)
    token, url = (
        tokens_of(ALICE)["loanbook"].value.get_secret_value(),
        httpx2.URL(servers.loan_book),
    )
    reader, writer = await asyncio.open_connection(url.host, url.port)
    head = {"Authorization": f"Bearer {token}", "Content-Length": "500", **ACCEPT}
    lines = [f"{k}: {v}" for k, v in {**head, **_named("decide_change_set")}.items()]
    writer.write(f"POST {url.path} HTTP/1.1\r\nHost: {url.netloc.decode()}\r\n".encode())
    writer.write("\r\n".join([*lines, "", '{"half": ']).encode())
    async with asyncio.timeout(3):
        assert b" 403 " in await reader.readline()
    writer.close()
    assert ((row := await log.one())["tool"], row["outcome"]) == ("decide_change_set", "denied")


async def test_odd_ids_dont_keep_a_call_out_of_the_log(servers: ServerUrls, log: Log) -> None:
    alice = Caller(servers, "filings", ALICE)
    for odd, kept in (("a\0b", "a\ufffdb"), ("x" * 9000, "x" * 200), ("\u202e}]'", "\u202e}]'")):
        await alice.error("get_outline", loan_id=LOAN, document_id=odd)
        row = await log.one()
        assert (row["outcome"], row["subject_ids"]["document_id"]) == ("error", kept)


async def test_what_isnt_a_tool_call_leaves_no_row(servers: ServerUrls, log: Log) -> None:
    async with httpx2.AsyncClient(trust_env=False) as http:
        token = tokens_of(ALICE)["loanbook"].value.get_secret_value()
        for method in ("tools/list", "ping", "no/such/method"):
            await ask(http, servers.loan_book, token, method)
        # Nobody is known here who could be named in a row.
        nobody = question("tools/call", name="get_terms", arguments={})
        assert (await http.post(servers.loan_book, json=nobody, headers=ACCEPT)).status_code == 401
    assert await log.new() == []


async def test_a_call_that_is_cut_off_is_in_the_log(
    desk: Desk, servers: ServerUrls, log: Log
) -> None:
    """Its caller is gone, and nothing was changed."""
    alice = request_headers(tokens_of(ALICE)["loanbook"], desk.job_id)
    async with desk.owner.begin() as conn:
        await conn.execute(  # as if somebody was at work on the loan
            text("SELECT pg_advisory_xact_lock(hashtextextended('loan ' || :loan, 0))"),
            {"loan": LOAN},
        )
        with pytest.raises(TimeoutError):
            async with (
                asyncio.timeout(1),
                connect(servers.loan_book, alice) as client,
            ):
                await client.call_tool("propose_changes", {**AGREEMENT, "lines": [MATURITY]})
        row = await log.one()
    assert (row["tool"], row["outcome"]) == ("propose_changes", "error")
    assert await desk.count("loanbook.change_sets") == 0


@pytest.mark.parametrize("is_modern", [True, False])
async def test_a_caller_who_hangs_up_while_the_row_is_written_leaves_exactly_one(
    desk: Desk, servers: ServerUrls, log: Log, is_modern: bool
) -> None:
    """The row says what really happened, although nobody was there any more to hear it."""
    job = {"X-Desk-Job": str(desk.job_id)}
    for person, tool, arguments, expected in (
        (ALICE, "get_change_sets", {"loan_id": LOAN}, "ok"),
        (ALICE, "submit_change_set", AGREEMENT, "refused"),  # nothing was proposed yet
        (ALICE, "decide_change_set", {"decision": {}}, "denied"),
        (DANA, "decide_change_set", {"decision": {}}, "error"),
    ):
        token = tokens_of(person)["loanbook"].value.get_secret_value()
        asked = question("tools/call", name=tool, arguments=arguments)
        headers = {**ACCEPT, **job, **(_named(tool) if is_modern else {})}
        async with desk.owner.begin() as conn:
            await conn.exec_driver_sql("LOCK TABLE audit.turn")
            with pytest.raises(httpx2.ReadTimeout):
                async with httpx2.AsyncClient(trust_env=False, timeout=0.5) as http:
                    await http.post(
                        servers.loan_book,
                        json=asked,
                        headers={**headers, "Authorization": f"Bearer {token}"},
                    )
            await asyncio.sleep(0.3)  # the server finds out
            assert await log.new() == []
        row = await log.one()
        await asyncio.sleep(0.3)
        assert await log.new() == []
        assert (row["tool"], row["outcome"]) == (tool, expected)


# --- If it can't be logged --------------------------------------------------------------


async def test_a_call_that_cant_be_logged_gets_no_answer_and_changes_nothing(
    desk: Desk, servers: ServerUrls, log: Log
) -> None:
    alice = Caller(servers, "loanbook", ALICE, desk.job_id)
    reader = Caller(servers, "filings", ALICE)
    read = {"loan_id": LOAN, "document_id": "credit-agreement", "section_id": "1.1"}
    async with desk.owner.begin() as conn:
        await conn.exec_driver_sql(
            "REVOKE EXECUTE ON FUNCTION audit.append FROM filings_app, loanbook_app"
        )
    try:
        for caller, tool, arguments in (
            (reader, "read_section", read),
            (alice, "get_terms", {"loan_id": LOAN, "as_of": "2024-01-16"}),
        ):
            said = await caller.error(tool, **arguments)
            assert said == (
                "This call couldn't be written to the audit log, so it gets no answer. Try again."
            )
        for tool, more in (("propose_changes", {"lines": [MATURITY]}), ("submit_change_set", {})):
            assert "audit log" in await alice.error(tool, **AGREEMENT, **more)
        token = tokens_of(ALICE)["loanbook"].value.get_secret_value()
        async with httpx2.AsyncClient(trust_env=False) as http:
            refused = await http.post(
                servers.loan_book,
                json=question("tools/call", name="decide_change_set", arguments={}),
                headers={
                    **ACCEPT,
                    **_named("decide_change_set"),
                    "Authorization": f"Bearer {token}",
                },
            )
            assert refused.status_code == 500
            # These make no sense, and not even that is said before it is in the log.
            unnamed = {"jsonrpc": "2.0", "method": "tools/call", "params": {}}
            for body in (question("tools/call", name="get_terms", arguments=7), unnamed):
                answer = b""
                with contextlib.suppress(httpx2.RemoteProtocolError):
                    async with http.stream(
                        "POST",
                        servers.loan_book,
                        json=body,
                        headers={**ACCEPT, "Authorization": f"Bearer {token}"},
                    ) as said:
                        if said.status_code == 200:  # an event stream that ends with no event
                            async for part in said.aiter_bytes():
                                answer += part
                        else:
                            assert said.status_code == 500
                assert answer == b""
    finally:
        async with desk.owner.begin() as conn:
            await conn.exec_driver_sql(
                "GRANT EXECUTE ON FUNCTION audit.append TO filings_app, loanbook_app"
            )
    assert await desk.count("loanbook.change_sets") == 0
    assert await log.new() == []
    assert "Maturity Date" in await reader("read_section", **read)


# --- The function in the database -------------------------------------------------------


async def test_the_log_is_an_audit_log(desk: Desk) -> None:
    await check_audit_log(
        PostgresAuditLog(desk.app), lambda: desk.rows("SELECT * FROM audit.events ORDER BY 1")
    )


async def test_a_server_cant_write_rows_in_the_other_ones_name(desk: Desk) -> None:
    """A filings server that somebody has taken over can't make up an approval."""
    async with open_engine(desk.settings, "filings_app") as filings:
        for role, engine, other in (
            ("filings_app", filings, "loanbook"),
            ("loanbook_app", desk.app, "filings"),
        ):
            with pytest.raises(Exception, match=f"{role} can only log its own calls"):
                await PostgresAuditLog(engine).append(
                    Event(server=other, tool="decide_change_set", outcome="ok", arguments_sha256="")
                )


async def test_what_the_database_cant_store_is_replaced(desk: Desk, log: Log) -> None:
    await PostgresAuditLog(desk.app).append(
        Event(
            server="loanbook",
            tool="a\ud800b\0",
            outcome="ok",
            arguments_sha256="",
            ids={"x\udfff": ["\ud83d", {"\0": "\0"}]},
            tool_use_id="\udc00",
        )
    )
    row = await log.one()
    assert (row["tool"], row["tool_use_id"]) == ("a?b\ufffd", "?")
    assert row["subject_ids"] == {"x?": ["?", {"\ufffd": "\ufffd"}]}


async def test_nobody_but_the_log_itself_can_keep_others_from_writing(desk: Desk) -> None:
    """The lock that lets one row in at a time isn't to be had outside of ``audit.append``."""
    for role in ("desk_api", "desk_worker", "filings_app", "loanbook_app"):
        async with open_engine(desk.settings, role) as engine:
            for statement in ("LOCK TABLE audit.turn", "SELECT FROM audit.turn"):
                async with engine.connect() as conn:
                    with pytest.raises(Exception, match="permission denied"):
                        await conn.exec_driver_sql(statement)


async def test_many_calls_at_once_make_one_chain(desk: Desk, servers: ServerUrls) -> None:
    before = await desk.count("audit.events")
    alice, reader = Caller(servers, "loanbook", ALICE), Caller(servers, "filings", ALICE)
    await asyncio.gather(
        *(alice("get_change_sets", loan_id=LOAN) for _ in range(15)),
        *(reader("list_filings", loan_id=LOAN) for _ in range(15)),
    )
    checked = await check_log(desk.app)
    assert checked.is_intact
    assert checked.rows == before + 30


async def test_a_server_that_hangs_doesnt_hold_up_the_log_for_good(desk: Desk) -> None:
    async with open_engine(desk.settings, "filings_app") as filings:
        for engine in (filings, desk.app):
            async with engine.connect() as conn:
                assert await conn.scalar(text("SHOW transaction_timeout")) == "15s"


async def test_a_snapshot_from_before_cant_fork_the_chain(desk: Desk) -> None:
    """A transaction that doesn't see the newest row would follow on an older one."""
    event = Event(server="loanbook", tool="get_terms", outcome="ok", arguments_sha256="")
    async with desk.app.connect() as old:
        await old.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        await old.execute(text("SELECT count(*) FROM audit.events"))
        await PostgresAuditLog(desk.app).append(event)
        with pytest.raises(Exception, match="one_row_follows_another"):
            await append(old, event)
    assert (await check_log(desk.app)).is_intact
