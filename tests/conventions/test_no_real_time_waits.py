"""Tests must not call time.sleep or replace the clock for the whole process."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parents[1]
CLOCK_NAMES = {"sleep", "time", "monotonic"}
DOTTED_NAMES = {f"time.{n}" for n in CLOCK_NAMES}


def _is_str(node: ast.AST, values: set[str]) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in values


def _callee(func: ast.AST) -> tuple[str | None, ast.AST | None]:
    if isinstance(func, ast.Attribute):
        return func.attr, func.value
    if isinstance(func, ast.Name):
        return func.id, None
    return None, None


def violations(source: str) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module == "time":
            if any(a.name == "sleep" for a in node.names):
                found.append(f"line {node.lineno}: from time import sleep")
        elif isinstance(node, ast.Call):
            name, owner = _callee(node.func)
            args = node.args
            if name == "sleep" and isinstance(owner, ast.Name) and owner.id == "time":
                found.append(f"line {node.lineno}: time.sleep call")
                continue
            is_attr = isinstance(node.func, ast.Attribute)
            if len(args) >= 2 and (
                (name == "setattr" and is_attr)
                or (name == "object" and isinstance(owner, ast.Name) and owner.id == "patch")
                or (name == "object" and isinstance(owner, ast.Attribute) and owner.attr == "patch")
            ):
                if (
                    isinstance(args[0], ast.Name)
                    and args[0].id == "time"
                    and _is_str(args[1], CLOCK_NAMES)
                ):
                    found.append(f"line {node.lineno}: process-wide replacement of time.{args[1].value}")
                    continue
            if args and name in {"setattr", "patch"} and _is_str(args[0], DOTTED_NAMES):
                found.append(f"line {node.lineno}: process-wide replacement of {args[0].value}")
    return found


def test_tests_do_not_wait_on_real_time():
    bad = {
        str(p.relative_to(TESTS)): v
        for p in sorted(TESTS.rglob("*.py"))
        if "__pycache__" not in p.parts and (v := violations(p.read_text(encoding="utf-8")))
    }
    assert not bad, bad


@pytest.mark.parametrize(
    "source",
    [
        "import time\ntime.sleep(0.1)\n",
        'monkeypatch.setattr("time.sleep", lambda s: None)\n',
        'monkeypatch.setattr(time, "monotonic", lambda: 0)\n',
        'mock.patch("time.sleep")\n',
        "from time import sleep\n",
    ],
)
def test_detects_violations(tmp_path, source):
    path = tmp_path / "sample.py"
    path.write_text(source, encoding="utf-8")
    found = violations(path.read_text(encoding="utf-8"))
    assert found
    assert all(f.startswith("line ") for f in found)


def test_module_local_patch_is_accepted(tmp_path):
    path = tmp_path / "sample.py"
    path.write_text(
        'monkeypatch.setattr("issuesmith.some_module.time.sleep", fake)\n'
        'monkeypatch.setattr(some_module, "sleep", fake)\n'
        'x = "time.sleep(1)"\n',
        encoding="utf-8",
    )
    assert not violations(path.read_text(encoding="utf-8"))
