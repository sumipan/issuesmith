"""No module under src/issuesmith imports fcntl or calls os.replace; ghdag.io owns both."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "issuesmith"


def violations(source: str) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import) and any(a.name.split(".")[0] == "fcntl" for a in node.names):
            found.append(f"line {node.lineno}: import fcntl")
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "fcntl":
            found.append(f"line {node.lineno}: from fcntl import")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "replace"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "os"
        ):
            found.append(f"line {node.lineno}: os.replace call")
    return found


def test_tree_has_no_local_atomic_io():
    bad = {
        str(p.relative_to(SRC)): v
        for p in sorted(SRC.rglob("*.py"))
        if (v := violations(p.read_text(encoding="utf-8")))
    }
    assert not bad, bad


@pytest.mark.parametrize("source", ["import fcntl", "from fcntl import flock", "os.replace(a, b)"])
def test_detects_violations(source):
    assert violations(source)


def test_clean_source_passes():
    assert not violations("import os\nx = 'a'.replace('a', 'b')\n")
