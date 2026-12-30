"""`desk filings inspect`, which needs no database."""

from pathlib import Path

import pytest

from loan_desk.cli import main
from tests.support import ROOT

SAMPLES = ROOT / "tests" / "fixtures" / "parser"


@pytest.fixture(autouse=True)
def _away_from_a_developers_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def test_the_report_lists_unknown_styles_with_counts(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["filings", "inspect", str(SAMPLES / "redline.htm")]) == 0
    shown = capsys.readouterr().out
    assert "Sections 2, blocks 4" in shown
    assert "Deleted passages 3 (32% of the text), inserted 2, hidden elements left out 0" in shown
    assert "1  <u>  (1 plain)  'with respect to all Loans, September 18, 2028'" in shown
    assert "1  color: red  (1 deleted)  '8.75%'" in shown


def test_the_section_ids_can_be_listed(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["filings", "inspect", "--sections", str(SAMPLES / "redline.htm")]) == 0
    lines = [" ".join(line.split()) for line in capsys.readouterr().out.splitlines()]
    assert "1.2 Section 1.2 Definitions" in lines
    assert "3.2 3.2 SOFR Provisions" in lines


def test_a_folder_is_read_file_by_file(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["filings", "inspect", str(SAMPLES)]) == 0
    shown = capsys.readouterr().out
    assert shown.index("agreement.htm") < shown.index("redline.htm")
    assert "Every inline style is one the parser knows." in shown


def test_text_from_a_file_cant_control_the_terminal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "x.htm"
    path.write_text("<p style='color:\x1b[2Jred'>a\x1b[2Jb</p>")
    assert main(["filings", "inspect", str(path)]) == 0
    assert "\x1b" not in capsys.readouterr().out


def test_an_unreadable_file_doesnt_stop_the_others(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "a.htm").write_text("<style>.x{text-decoration:line-through}</style><p>a</p>")
    (tmp_path / "b.HTML").write_text("<p>b</p>")
    (tmp_path / "notes.txt").write_text("not a filing")
    assert main(["filings", "inspect", str(tmp_path)]) == 1
    shown = capsys.readouterr()
    assert "Can't be read: it has a style sheet" in shown.out
    assert "Sections 1, blocks 1" in shown.out
    assert "notes" not in shown.out
    assert "some files can't be read" in shown.err


def test_a_folder_without_filings_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["filings", "inspect", str(tmp_path)]) == 1
    assert "no .htm or .html files" in capsys.readouterr().err
