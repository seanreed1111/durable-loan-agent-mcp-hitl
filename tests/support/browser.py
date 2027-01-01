"""Goes through the desk's pages and Keycloak's the way a browser does, without being one.

It keeps cookies for each host, path and all, follows redirects, and fills in forms. It also holds
the pages to two things that a real browser insists on and that a plain HTTP client doesn't notice:
after a form, the page's own policy (``form-action``) decides where the browser may be sent, and
the ``Origin`` header says where the form was.

Browsers take every name under ``localhost`` to be this computer. Python doesn't, so ``reach`` says
where each name really is.
"""

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx2
from bs4 import BeautifulSoup, Tag

from loan_desk.settings import Settings

MOST_REDIRECTS = 20  # as in Chrome


class BlockedByTheBrowser(Exception):
    """A real browser wouldn't have gone on here."""


class Browser:
    def __init__(self, reach: Mapping[str, str]) -> None:
        self._reach = reach
        self._http = httpx2.AsyncClient(
            trust_env=False,
            timeout=30,
            # The server closes a connection that was idle for five seconds, which could be just
            # when a test goes on.
            limits=httpx2.Limits(max_keepalive_connections=0),
        )
        self.cookies: dict[tuple[str, str, str], str] = {}  # by host, path and name
        self.address = ""
        self.page = httpx2.Response(204)
        self.went: list[str] = []  # every address of the last visit

    @classmethod
    def for_desk(cls, settings: Settings) -> "Browser":
        """On this computer, where the desk listens at 127.0.0.1."""
        desk, keycloak = urlsplit(settings.desk_url), urlsplit(settings.sign_in_issuer)
        return cls(
            {
                desk.netloc: f"127.0.0.1:{desk.port}",
                keycloak.netloc: urlsplit(settings.keycloak_url).netloc,
            }
        )

    async def __aenter__(self) -> "Browser":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._http.aclose()

    async def open(self, address: str) -> httpx2.Response:
        self.went = []
        return await self._go("GET", address, None, None)

    async def follow(self, label: str) -> httpx2.Response:
        """A link with these words."""
        link = next(a for a in self._html().find_all("a") if a.get_text(strip=True) == label)
        return await self.open(urljoin(self.address, str(link["href"])))

    async def press(self, label: str, number: int = 0, /, **typed: str) -> httpx2.Response:
        """The button with these words, with what was typed into its form."""
        buttons = [
            button
            for button in self._html().find_all(["button", "input"])
            if label in (button.get_text(strip=True), button.get("value"))
            and button.get("type", "submit") == "submit"
        ]
        form = buttons[number].find_parent("form")
        assert isinstance(form, Tag)
        fields = _filled_in(form, typed)
        allowed = _form_action(self.page, self.address)
        self.went = []
        action = urljoin(self.address, str(form["action"]))
        return await self._go("POST", action, fields, allowed)

    def fields(self, kind: str) -> list[str]:
        """The names of the fields of this kind, such as radio or date, in order."""
        found = self._html().find_all("input", attrs={"type": kind})
        return list(dict.fromkeys(str(field["name"]) for field in found))

    def choices(self, value: str) -> dict[str, str]:
        """This answer for every question that has radio buttons."""
        return dict.fromkeys(self.fields("radio"), value)

    def shows(self) -> str:
        """The words on the page."""
        return " ".join(self._html().get_text(" ").split())

    def buttons(self) -> list[str]:
        return [button.get_text(strip=True) for button in self._html().find_all("button")]

    def cookie(self, name: str) -> str | None:
        return next((v for (_, _, n), v in self.cookies.items() if n == name), None)

    def _html(self) -> BeautifulSoup:
        return BeautifulSoup(self.page.text, "html.parser")

    async def _go(
        self, method: str, address: str, form: dict[str, str] | None, allowed: set[str] | None
    ) -> httpx2.Response:
        came_from = _origin(self.address) if self.address else None
        for _ in range(MOST_REDIRECTS):
            if not urlsplit(address).path:
                address = urlsplit(address)._replace(path="/").geturl()
            if allowed is not None and _origin(address) not in allowed:
                raise BlockedByTheBrowser(f"The page doesn't let a form lead to {address}")
            self.went.append(address)
            headers = {"Origin": came_from} if method == "POST" and came_from else {}
            self.page = await self._request(method, address, headers, form)
            self.address = address
            if not self.page.is_redirect:
                return self.page
            address = urljoin(address, self.page.headers["location"])
            if self.page.status_code in (302, 303):
                method, form = "GET", None
        raise BlockedByTheBrowser("Too many redirects")

    async def _request(
        self, method: str, address: str, headers: dict[str, str], form: dict[str, str] | None
    ) -> httpx2.Response:
        parts = urlsplit(address)
        cookies = "; ".join(
            f"{name}={value}"
            for (host, path, name), value in self.cookies.items()
            if host == parts.hostname and _is_under(parts.path, path)
        )
        answer = await self._http.request(
            method,
            parts._replace(netloc=self._reach[parts.netloc]).geturl(),
            headers={**headers, "Host": parts.netloc, "Cookie": cookies},
            data=form,
        )
        for line in answer.headers.get_list("set-cookie"):
            self._keep(str(parts.hostname), line)
        return answer

    def _keep(self, host: str, line: str) -> None:
        first, *rest = [part.strip() for part in line.split(";")]
        name, _, value = first.partition("=")
        attributes: dict[str, Any] = {
            key.lower(): content for key, _, content in (part.partition("=") for part in rest)
        }
        where = (host, attributes.get("path", "/"), name)
        if attributes.get("max-age") == "0" or not value.strip('"'):
            self.cookies.pop(where, None)
        else:
            self.cookies[where] = value


def _filled_in(form: Tag, typed: Mapping[str, str]) -> dict[str, str]:
    """What the form would send. Of some radio buttons, only the one that is chosen counts."""
    fields: dict[str, str] = {}
    for field in form.find_all(["input", "textarea"]):
        name, value = str(field.get("name", "")), str(field.get("value", ""))
        if field.name == "textarea":
            fields[name] = field.get_text()
        elif field.get("type") != "radio":
            fields[name] = value
        elif field.has_attr("checked") or typed.get(name) == value:
            fields[name] = typed.get(name, value)
        elif name in typed:
            choices = form.find_all("input", attrs={"name": name})
            assert typed[name] in [choice["value"] for choice in choices], typed
    fields.pop("", None)
    fields |= typed
    asked = {str(f["name"]) for f in form.find_all(["input", "textarea"]) if f.has_attr("required")}
    if missing := [name for name in asked if not fields.get(name)]:
        raise BlockedByTheBrowser(f"The browser asks for {', '.join(missing)} first")
    return fields


def _origin(address: str) -> str:
    parts = urlsplit(address)
    return f"{parts.scheme}://{parts.netloc}"


def _is_under(path: str, cookie_path: str) -> bool:
    return path == cookie_path or path.startswith(cookie_path.rstrip("/") + "/")


def _form_action(page: httpx2.Response, address: str) -> set[str] | None:
    """Where the page lets its forms lead, or None if it doesn't say."""
    policy = page.headers.get("content-security-policy", "")
    found = re.search(r"form-action ([^;]*)", policy)
    if found is None:
        return None
    return {_origin(address) if part == "'self'" else part for part in found[1].split()}
