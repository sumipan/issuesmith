"""Convention: ghdag is imported only through its supported public import paths."""

from __future__ import annotations

import ast
import importlib
import inspect
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _name_violation(module_name: str, name: str) -> bool:
    if name == "*":
        return True
    try:
        module = importlib.import_module(module_name)
    except ImportError:
        return False
    exported = getattr(module, "__all__", None)
    if exported is not None:
        if name not in exported:
            return True
    elif name.startswith("_"):
        return True
    return inspect.ismodule(getattr(module, name, None))


def find_violations(source: str) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        text = ast.unparse(node) if isinstance(node, (ast.Import, ast.ImportFrom)) else ""
        if isinstance(node, ast.Import):
            if any(a.name.startswith("ghdag.") and a.name.count(".") >= 2 for a in node.names):
                found.append((node.lineno, text))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level or not (mod == "ghdag" or mod.startswith("ghdag.")):
                continue
            if mod.count(".") >= 2:
                found.append((node.lineno, text))
            elif any(_name_violation(mod, a.name) for a in node.names):
                found.append((node.lineno, text))
    return sorted(found)


@pytest.mark.parametrize(
    "source",
    [
        "from ghdag.io.exec_jsonl import extract_uuid",
        "from ghdag.io import done",
        "from ghdag import config",
        "from ghdag import status",
        "import ghdag.io.done",
    ],
)
def test_violations_detected(source: str) -> None:
    assert len(find_violations(source)) == 1


@pytest.mark.parametrize(
    "source",
    [
        "from ghdag.io import mark_done",
        "from ghdag.status import StepStatus",
        "import ghdag.forge",
        "from ghdag import GhdagError",
    ],
)
def test_public_imports_allowed(source: str) -> None:
    assert find_violations(source) == []


def test_tree_has_no_private_ghdag_imports() -> None:
    this = Path(__file__).resolve()
    hits: list[str] = []
    for base in (ROOT / "src" / "issuesmith", ROOT / "tests"):
        for path in sorted(base.rglob("*.py")):
            if path.resolve() == this:
                continue
            for line, text in find_violations(path.read_text(encoding="utf-8")):
                hits.append(f"{path.relative_to(ROOT)}:{line}: {text}")
    assert not hits, "\n".join(hits)
