"""Code from earlier repos is copied in with its source commit, never imported."""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
OLD_PACKAGES = {
    "agentic_credit_rag",
    "credit_agreement_rag",
    "dep_doctor",
    "ingest",
    "intermediate_agentic_harness",
    "rag_source_datasets",
}
FILES = sorted([*(ROOT / "src").rglob("*.py"), *(ROOT / "tests").rglob("*.py")])


def _imported_packages(source: str) -> set[str]:
    modules: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.append(node.module)
    return {module.split(".")[0] for module in modules}


@pytest.mark.parametrize("path", FILES, ids=lambda p: str(p.relative_to(ROOT)))
def test_nothing_is_imported_from_an_old_repo(path: Path) -> None:
    assert _imported_packages(path.read_text(encoding="utf-8")) & OLD_PACKAGES == set()


def test_the_check_sees_both_kinds_of_import() -> None:
    source = "import dep_doctor.transcripts\nfrom ingest.queue import claim\n"
    assert _imported_packages(source) == {"dep_doctor", "ingest"}
