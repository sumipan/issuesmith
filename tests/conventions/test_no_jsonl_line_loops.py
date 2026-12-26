"""No module under src/issuesmith parses JSONL line by line itself; ghdag.io.read_jsonl owns that."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "issuesmith"

ALLOWED: dict[tuple[str, str], str] = {
    ("queue_store.py", "QueueStore.prune_unknown_phase_requests"): (
        "unreadable lines are written back byte for byte"
    ),
}


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _is_line_source(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in ("splitlines", "open"):
        return True
    return isinstance(func, ast.Name) and func.id == "open"


def _unwrap(node: ast.AST) -> ast.AST:
    while (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ("enumerate", "reversed")
        and node.args
    ):
        node = node.args[0]
    return node


def _is_json_loads(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "loads"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "json"
    )


def _targets(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _scan_function(func: ast.AST, qualname: str, found: list[tuple[str, int]]) -> None:
    line_names: set[str] = set()
    for node in ast.walk(func):
        if isinstance(node, ast.Assign) and _is_line_source(node.value):
            for t in node.targets:
                line_names |= _targets(t)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if _is_line_source(item.context_expr) and item.optional_vars is not None:
                    line_names |= _targets(item.optional_vars)

    def is_lines(it: ast.AST) -> bool:
        it = _unwrap(it)
        return _is_line_source(it) or (isinstance(it, ast.Name) and it.id in line_names)

    def matches(target: ast.AST, body: list[ast.AST]) -> bool:
        values = _targets(target)
        for stmt in body:
            for n in ast.walk(stmt):
                if isinstance(n, ast.Assign) and _names(n.value) & values:
                    for t in n.targets:
                        values |= _targets(t)
        for stmt in body:
            for n in ast.walk(stmt):
                if _is_json_loads(n) and n.args and _names(n.args[0]) & values:
                    return True
        return False

    for node in ast.walk(func):
        if isinstance(node, (ast.For, ast.AsyncFor)):
            if is_lines(node.iter) and matches(node.target, node.body):
                found.append((qualname, node.lineno))
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            elts = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
            for gen in node.generators:
                if is_lines(gen.iter) and matches(gen.target, elts):
                    found.append((qualname, node.lineno))


def find_line_loops(source: str) -> list[tuple[str, int]]:
    found: list[tuple[str, int]] = []
    tree = ast.parse(source)

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                visit(node.body, f"{prefix}{node.name}.")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _scan_function(node, f"{prefix}{node.name}", found)

    visit(tree.body, "")
    return found


def _tree_matches() -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for p in sorted(SRC.rglob("*.py")):
        rel = p.relative_to(SRC).as_posix()
        for name, _line in find_line_loops(p.read_text(encoding="utf-8")):
            out.add((rel, name))
    return out


def test_tree_has_no_jsonl_line_loops():
    bad = sorted(_tree_matches() - set(ALLOWED))
    assert not bad, bad


def test_allowed_entries_still_match():
    stale = sorted(set(ALLOWED) - _tree_matches())
    assert not stale, stale


@pytest.mark.parametrize(
    "source",
    [
        "def f(p):\n    for line in p.read_text().splitlines():\n        json.loads(line)\n",
        "def f(text):\n    for n, raw in enumerate(text.splitlines(), 1):\n"
        "        line = raw.strip()\n        json.loads(line)\n",
        "def f(p):\n    with p.open() as fh:\n        for line in fh:\n            json.loads(line)\n",
        "def f(p):\n    lines = p.read_text().splitlines()\n    for line in lines:\n        json.loads(line)\n",
    ],
)
def test_detects(source):
    assert len(find_line_loops(source)) == 1


@pytest.mark.parametrize(
    "source",
    [
        "def f(p):\n    return json.loads(p.read_text())\n",
        "def f(blocks):\n    for b in blocks:\n        json.loads(b)\n",
    ],
)
def test_ignores(source):
    assert find_line_loops(source) == []
