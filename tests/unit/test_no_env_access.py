"""Fails if any code reads or writes environment variables directly.

All configuration goes through loan_desk.settings.Settings, built once per entry point. Ruff's
banned-api rule catches `os.environ` and friends. This test also catches aliases such as
`from os import environ`, pytest's monkeypatch.setenv, mock.patch.dict("os.environ"), python-dotenv
and a second BaseSettings subclass.

Copied from github.com/seanreed1111/agentic-credit-rag (MIT) at
09bed911187a9362c2cd767411ea08ad82b63879, tests/unit/test_no_env_access.py. Changed:
every Python folder is scanned, more ways in are caught, and the checks for
credit-agreement-rag's own settings are gone.
"""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
FORBIDDEN_NAMES = {
    "environ",
    "environb",
    "getenv",
    "getenvb",
    "putenv",
    "unsetenv",
    "setenv",
    "delenv",
    "expandvars",
    "load_dotenv",
    "dotenv_values",
}
SOURCE_FILES = sorted((ROOT / "src").rglob("*.py"))
NOT_OURS = {"build", "data", "dist"}  # and every folder that starts with a dot
FILES = sorted(
    path
    for top in ROOT.iterdir()
    if not top.name.startswith(".") and top.name not in NOT_OURS
    for path in ([top] if top.suffix == ".py" else top.rglob("*.py"))
)


def _is_getattr_argument(node: ast.Constant, tree: ast.Module) -> bool:
    return any(
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id in {"getattr", "setattr"}
        and node in call.args
        for call in ast.walk(tree)
    )


def _violations(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        name = None
        if isinstance(node, ast.Attribute):
            name = node.attr
        elif isinstance(node, ast.Name):
            name = node.id
        elif isinstance(node, ast.alias):
            name = node.name
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            # getattr(os, "environ") and mock.patch.dict("os.environ", ...)
            name = node.value.removeprefix("os.")
            if node.value == name and not _is_getattr_argument(node, tree):
                name = None
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            name = "environ" if any(a.name == "*" for a in node.names) else None
        if name in FORBIDDEN_NAMES:
            found.append(f"{path.name}:{getattr(node, 'lineno', '?')} uses {name}")
    return found


@pytest.mark.parametrize("path", FILES, ids=lambda p: str(p.relative_to(ROOT)))
def test_no_direct_environment_access(path: Path) -> None:
    assert _violations(path) == []


def test_only_one_settings_class_in_the_package() -> None:
    classes = [
        f"{path.name}:{node.name}"
        for path in SOURCE_FILES
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.ClassDef)
        and any("BaseSettings" in ast.unparse(base) for base in node.bases)
    ]
    assert classes == ["settings.py:Settings"]


@pytest.mark.parametrize(
    ("line", "name"),
    [
        ("from os import getenv", "getenv"),
        ("from os import environ as e", "environ"),
        ("from os import *", "environ"),
        ("key = os.environ['X']", "environ"),
        ("key = getattr(os, 'environ')['X']", "environ"),
        ("path = os.path.expandvars('$X')", "expandvars"),
        ("monkeypatch.setenv('X', '1')", "setenv"),
        ("mock.patch.dict('os.environ', {'X': '1'})", "environ"),
        ("from dotenv import load_dotenv", "load_dotenv"),
    ],
)
def test_the_check_catches_violations(tmp_path: Path, line: str, name: str) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text(f"import os\n{line}\n")
    assert _violations(bad) == [f"bad.py:2 uses {name}"]


def test_the_check_allows_words_that_only_look_alike(tmp_path: Path) -> None:
    fine = tmp_path / "fine.py"
    fine.write_text("'environ'\nenvironment = 'the os.environ rule'\n")
    assert _violations(fine) == []
