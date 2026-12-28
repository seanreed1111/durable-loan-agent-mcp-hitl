from importlib.metadata import entry_points
from pathlib import Path

import pytest

from loan_desk import __version__
from loan_desk.cli import main


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["--version"])
    assert stopped.value.code == 0
    assert capsys.readouterr().out == f"desk {__version__}\n"


def test_the_desk_command_is_installed() -> None:
    (command,) = entry_points(group="console_scripts", name="desk")
    assert command.load() is main


def test_no_command_prints_help(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)  # away from a developer's own .env
    assert main([]) == 0
    assert capsys.readouterr().out.startswith("usage: desk")


def test_a_bad_setting_stops_at_start_up_without_showing_its_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".env").write_text("DESK_MODEL_SOURCE=FAKEFAKEFAKE-pasted-key\n")
    monkeypatch.chdir(tmp_path)
    assert main([]) == 2
    shown = capsys.readouterr()
    assert "DESK_MODEL_SOURCE" in shown.err
    assert "FAKEFAKEFAKE" not in shown.err + shown.out
