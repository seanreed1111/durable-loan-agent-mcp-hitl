"""Every test that the threat model names is there. A renamed one would leave a claim behind."""

import re

from tests.support import ROOT

DOCUMENT = (ROOT / "docs" / "loan-desk-threat-model.md").read_text()


def test_the_named_tests_exist() -> None:
    named = re.findall(r"`(tests/\S+\.py)::(\w+)`", DOCUMENT)
    assert len(named) > 30
    for path, name in named:
        assert re.search(rf"^(async )?def {name}\(", (ROOT / path).read_text(), re.MULTILINE), name


def test_every_threat_names_one() -> None:
    rows = [line for line in DOCUMENT.splitlines() if line.startswith("| ")]
    threats = [row for row in rows if not row.startswith("| Attack")]
    assert len(threats) > 20
    assert [row for row in threats if "::test_" not in row] == []


def test_every_link_in_it_leads_somewhere() -> None:
    headings = re.findall(r"^#+ (.+)$", DOCUMENT, re.MULTILINE)
    places = {re.sub(r"[^\w\s-]", "", h.casefold()).replace(" ", "-") for h in headings}
    links = re.findall(r"\]\(#([^)]+)\)", DOCUMENT)
    assert links
    assert set(links) <= places
