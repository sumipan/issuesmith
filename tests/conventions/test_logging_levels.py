"""LG7: library code must not configure logging handlers or levels (#10209)."""
from __future__ import annotations

import ast

import pytest

from tests.conventions._util import SRC, py_files

_ROOT_CALLS = frozenset(
    {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}
)
_HANDLER_CALLS = frozenset({"basicConfig", "addHandler", "setLevel"})


def _is_logging_name(node: ast.expr) -> bool:
    return isinstance(node, ast.Name) and node.id == "logging"


def _is_dunder_name(node: ast.expr) -> bool:
    return isinstance(node, ast.Name) and node.id == "__name__"


def _violations(source: str, path: str) -> list[tuple[str, int, str]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    out: list[tuple[str, int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if func.attr in _HANDLER_CALLS:
            if func.attr == "basicConfig" and _is_logging_name(func.value):
                out.append((path, node.lineno, "LG7: logging.basicConfig configures the root logger"))
            elif func.attr in ("addHandler", "setLevel"):
                out.append(
                    (path, node.lineno, f"LG7: .{func.attr}() configures logging handlers or level"),
                )
            continue
        if _is_logging_name(func.value):
            if func.attr == "getLogger":
                if not node.args or not _is_dunder_name(node.args[0]):
                    out.append(
                        (path, node.lineno, "LG7: logging.getLogger must be called with __name__ only"),
                    )
            elif func.attr in _ROOT_CALLS:
                out.append(
                    (path, node.lineno, f"LG7: do not call logging.{func.attr} on the root logger"),
                )
    return out


def test_src_has_no_lg7_violations() -> None:
    found: list[tuple[str, int, str]] = []
    for path in py_files(SRC):
        rel = str(path.relative_to(SRC.parent))
        found.extend(_violations(path.read_text(encoding="utf-8"), rel))
    assert found == [], "\n".join(f"{p}:{line}: {msg}" for p, line, msg in found)


@pytest.mark.parametrize(
    "source",
    [
        "import logging\nlogging.basicConfig()\n",
        "import logging\nlogging.getLogger(__name__).addHandler(h)\n",
        "import logging\nlogging.getLogger(__name__).setLevel(10)\n",
    ],
)
def test_handler_config_calls_are_reported(source: str) -> None:
    hits = _violations(source, "sample.py")
    assert len(hits) == 1
    assert hits[0][1] == 2
    assert "LG7" in hits[0][2]


@pytest.mark.parametrize(
    "source,violates",
    [
        ('import logging\nlogging.getLogger("x")\n', True),
        ('import logging\nlogging.warning("x")\n', True),
        ("import logging\nlogging.getLogger(__name__)\n", False),
    ],
)
def test_logger_name_and_root_calls_are_reported(source: str, violates: bool) -> None:
    hits = _violations(source, "sample.py")
    if violates:
        assert len(hits) == 1
        assert hits[0][1] == 2
        assert "LG7" in hits[0][2]
    else:
        assert hits == []
