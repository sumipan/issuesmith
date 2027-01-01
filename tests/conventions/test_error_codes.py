"""Every literal ``fail()`` code and every error class code is in ``ERROR_EXIT``."""

from __future__ import annotations

import ast
import importlib
import pkgutil
import re
import subprocess
import sys
from pathlib import Path

import pytest

import issuesmith
from issuesmith.cli_errors import ERROR_EXIT
from issuesmith.errors import IssuesmithError

PKG = Path(issuesmith.__file__).resolve().parent


def find_unknown_fail_codes(source: str) -> list[tuple[int, str]]:
    """Return ``(lineno, code)`` for literal ``fail()`` codes not in ``ERROR_EXIT``."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "fail"):
            continue
        if not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str) and first.value not in ERROR_EXIT:
            found.append((node.lineno, first.value))
    return sorted(found)


def test_fail_codes_are_registered():
    for path in sorted(PKG.rglob("*.py")):
        unknown = find_unknown_fail_codes(path.read_text(encoding="utf-8"))
        assert unknown == [], f"{path}: {unknown}"


def test_scan_reports_unknown_code():
    source = (PKG / "cli.py").read_text(encoding="utf-8")
    if not source.endswith("\n"):
        source += "\n"
    added = source + 'def _x():\n    return fail("NO_SUCH_CODE", "boom")\n'
    expected = added.count("\n")
    assert find_unknown_fail_codes(added) == [(expected, "NO_SUCH_CODE")]


def _subclasses(cls: type) -> set[type]:
    out: set[type] = set()
    for sub in cls.__subclasses__():
        out.add(sub)
        out |= _subclasses(sub)
    return out


def test_error_subclass_codes_are_registered():
    for info in pkgutil.walk_packages(issuesmith.__path__, "issuesmith."):
        importlib.import_module(info.name)
    for cls in {IssuesmithError} | _subclasses(IssuesmithError):
        assert cls.code in ERROR_EXIT, f"{cls.__module__}.{cls.__name__}: {cls.code}"


def test_read_only_registered_without_cli():
    script = (
        "import sys\n"
        "from issuesmith.cli_errors import ERROR_EXIT\n"
        "assert 'issuesmith.cli' not in sys.modules\n"
        "print(ERROR_EXIT['READ_ONLY'])\n"
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "1"


def test_exit_statuses_unchanged():
    assert ERROR_EXIT == {
        "UNKNOWN_COMMAND": 2,
        "UNKNOWN_ARGUMENT": 2,
        "MISSING_ARGUMENT": 2,
        "INVALID_VALUE": 2,
        "NOT_FOUND": 1,
        "CONFIG_ERROR": 1,
        "CONFIG_UNKNOWN_GATE": 1,
        "CONFIG_UNKNOWN_KEY": 1,
        "FAILED": 1,
        "CONFLICT": 1,
        "READ_ONLY": 1,
    }


def readme_error_codes(text: str) -> dict[str, int]:
    """Map code -> exit status from the README ``### CLI error codes`` table."""
    lines = text.splitlines()
    start = lines.index("### CLI error codes")
    codes: dict[str, int] = {}
    seen_table = False
    for line in lines[start + 1 :]:
        if line.startswith("|"):
            seen_table = True
            m = re.match(r"\|\s*`([^`]+)`\s*\|\s*(\d+)\s*\|", line)
            if m:
                codes[m.group(1)] = int(m.group(2))
        elif seen_table and not line.strip():
            break
    return codes


def test_readme_error_codes_match_error_exit(pytestconfig: pytest.Config):
    text = (pytestconfig.rootpath / "README.md").read_text(encoding="utf-8")
    documented = readme_error_codes(text)
    missing = sorted(set(ERROR_EXIT) - set(documented))
    extra = sorted(set(documented) - set(ERROR_EXIT))
    differing = sorted(c for c in set(documented) & set(ERROR_EXIT) if documented[c] != ERROR_EXIT[c])
    assert documented == ERROR_EXIT, (
        f"missing from README: {missing}; not in ERROR_EXIT: {extra}; different exit status: {differing}"
    )


def _error_table(codes: dict[str, int]) -> str:
    rows = "\n".join(f"| `{c}` | {n} | x |" for c, n in codes.items())
    return f"### CLI error codes\n\ntext\n\n| Code | Exit | When |\n|---|---|---|\n{rows}\n\nafter\n"


def test_readme_error_code_parser_detects_differences():
    assert readme_error_codes(_error_table(ERROR_EXIT)) == ERROR_EXIT
    first = next(iter(ERROR_EXIT))
    removed = {c: n for c, n in ERROR_EXIT.items() if c != first}
    assert readme_error_codes(_error_table(removed)) != ERROR_EXIT
    changed = {**ERROR_EXIT, first: ERROR_EXIT[first] + 1}
    assert readme_error_codes(_error_table(changed)) != ERROR_EXIT
