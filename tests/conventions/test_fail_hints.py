"""Every ``fail()`` call in the verify and queue commands passes a hint."""

from __future__ import annotations

import ast
from pathlib import Path

import issuesmith

PKG = Path(issuesmith.__file__).resolve().parent
FILES = ("step_verify.py", "queue.py")


def find_fail_calls_without_hint(source: str) -> list[int]:
    """Return line numbers of ``fail(...)`` calls with no hint argument."""
    lines: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "fail"):
            continue
        if len(node.args) >= 3 or any(k.arg is None or k.arg == "hint" for k in node.keywords):
            continue
        lines.append(node.lineno)
    return sorted(lines)


def test_no_fail_without_hint():
    for name in FILES:
        assert find_fail_calls_without_hint((PKG / name).read_text(encoding="utf-8")) == [], name


def test_scan_reports_added_call():
    source = (PKG / "queue.py").read_text(encoding="utf-8")
    if not source.endswith("\n"):
        source += "\n"
    added = source + 'def _x():\n    return fail("FAILED", "boom")\n'
    expected = added.count("\n")  # the call is the last line
    assert find_fail_calls_without_hint(added) == [expected]
