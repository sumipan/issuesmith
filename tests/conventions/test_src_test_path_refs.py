"""``tests/...py`` paths named in comments and docstrings under ``src/issuesmith`` must exist."""
from __future__ import annotations

import ast
import io
import re
import tokenize
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_TEST_PATH_RE = re.compile(r"(?<![\w/])tests/[\w./-]+\.py\b")


def _texts(source: str) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            found.append((tok.start[0], tok.string))
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            doc = ast.get_docstring(node, clean=False)
            if doc is None:
                continue
            body = node.body[0]
            line = getattr(body, "lineno", 1)
            found.append((line, doc))
    return found


def find_missing_test_refs(root: Path, files: Iterable[Path]) -> list[tuple[str, int, str]]:
    missing: list[tuple[str, int, str]] = []
    for file in files:
        source = file.read_text(encoding="utf-8")
        for line, text in _texts(source):
            for match in _TEST_PATH_RE.finditer(text):
                path = match.group(0)
                if not (root / path).exists():
                    missing.append((str(file), line, path))
    return missing


def test_src_test_path_refs_exist():
    hits = find_missing_test_refs(ROOT, sorted((ROOT / "src/issuesmith").rglob("*.py")))
    for hit in hits:
        print(hit)
    assert hits == []


def test_find_missing_test_refs_reports_missing_path(tmp_path):
    module = tmp_path / "mod.py"
    module.write_text(
        "# see tests/does_not_exist.py\n"
        '"""Globs like tests/**/*.py are not file references."""\n',
        encoding="utf-8",
    )

    hits = find_missing_test_refs(tmp_path, [module])

    assert [h[2] for h in hits] == ["tests/does_not_exist.py"]
