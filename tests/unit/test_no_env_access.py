"""Fails if any code reads or writes environment variables directly.

All configuration goes through loan_desk.settings.Settings, built once per entry point. Ruff's
banned-api rule catches `os.environ` and friends. This test also catches aliases such as
`from os import environ`, pytest's monkeypatch.setenv and a second BaseSettings subclass.

Copied from github.com/seanreed1111/agentic-credit-rag (MIT) at
09bed911187a9362c2cd767411ea08ad82b63879, tests/unit/test_no_env_access.py. Changed: the
checks for credit-agreement-rag's own settings are gone.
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
}
SOURCE_FILES = sorted((ROOT / "src").rglob("*.py"))
FILES = sorted([*SOURCE_FILES, *(ROOT / "tests").rglob("*.py")])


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


def test_the_check_catches_violations(tmp_path: Path) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text("import os\nfrom os import getenv\nkey = os.environ['X']\n")
    assert sorted(_violations(bad)) == ["bad.py:2 uses getenv", "bad.py:3 uses environ"]
