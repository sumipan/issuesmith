"""Test modules must not import from other test modules.

This guards the collection command ``pytest -q`` run from the repository root
through the console script (as CI runs it). ``python -m pytest`` adds the
repository root to ``sys.path`` and hides ``tests.`` imports that fail there.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests"

ALLOWED: dict[str, str] = {
    "tests/test_andon_design_changed.py": "shared helpers not yet moved out of test_resume_design_changed (phase 2)",
    "tests/test_develop_merge_without_pr.py": "shared helpers not yet moved out of test_develop_merge_checks_wait (phase 2)",
    "tests/test_resume_findings.py": "shared helpers not yet moved out of test_develop_implement_design_steps (phase 2)",
}


def _forbidden(module: str) -> bool:
    first = module.split(".")[0]
    return first == "tests" or first == "conftest" or first.startswith("test_")


def find_cross_test_imports(source: str) -> list[tuple[int, str]]:
    """Return ``(line, module)`` for each absolute import of a test module."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, a.name) for a in node.names if _forbidden(a.name))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if _forbidden(node.module):
                found.append((node.lineno, node.module))
    return sorted(found)


def _scan() -> dict[str, list[tuple[int, str]]]:
    result: dict[str, list[tuple[int, str]]] = {}
    for path in sorted(TESTS.rglob("*.py")):
        hits = find_cross_test_imports(path.read_text())
        if hits:
            result[path.relative_to(ROOT).as_posix()] = hits
    return result


def test_no_cross_test_imports():
    offenders = [
        f"{rel}:{line}: imports {module}"
        for rel, hits in _scan().items()
        if rel not in ALLOWED
        for line, module in hits
    ]
    assert not offenders, "cross-test imports:\n" + "\n".join(offenders)


def test_allowed_entries_still_violate():
    found = _scan()
    stale = [rel for rel in ALLOWED if not (ROOT / rel).exists() or rel not in found]
    assert not stale, f"remove from ALLOWED: {stale}"


def test_scan_flags_tests_package_import(tmp_path):
    def scan(text: str) -> list[tuple[int, str]]:
        f = tmp_path / "sample.py"
        f.write_text(text)
        return find_cross_test_imports(f.read_text())

    assert scan("from tests.x import y\n") == [(1, "tests.x")]
    assert scan("import tests.x\n") == [(1, "tests.x")]
    assert scan("from test_other import z\n") == [(1, "test_other")]
    assert scan("from conftest import w\n") == [(1, "conftest")]
    assert scan("from issuesmith import config\n") == []
    assert scan("from . import test_x\nfrom .test_x import a\n") == []
