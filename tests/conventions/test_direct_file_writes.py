"""File writes go through ``ghdag.io``; direct write primitives need an allow-list entry."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "issuesmith"

ALLOWED: dict[tuple[str, str], str] = {
    ("target_checks.py", "write_text"): "setup-command cache marker; not yet migrated to ghdag.io",
    ("engine.py", "write_text"): "fills a private mkstemp file for the LLM prompt",
    ("convert_to_milestone.py", "write_text"): "creates an empty cancel marker file",
    ("ops/rehearse.py", "write_text"): "seeds files in a throwaway rehearsal repository",
    ("ops/version_bump.py", "write_text"): "rewrites pyproject.toml and CHANGELOG.md inside a git worktree",
    ("ops/publish.py", "write_text"): "resolves CHANGELOG conflict markers inside a git worktree",
    ("lines/develop/split.py", "write_text"): "fills a private mkstemp file for the child body",
    ("lines/develop/pin.py", "write_text"): "rewrites language pack and pyproject.toml inside a git worktree",
    ("lines/develop/implement.py", "write_text"): "fills a private mkstemp file for the LLM prompt",
    ("lines/__init__.py", "write_bytes"): "copies packaged line files into a fresh directory",
    ("ops/dispatch.py", "open-write"): "writes the rendered bash step into a private mkstemp file",
    ("diagnose.py", "open-write"): "JSONL append; not yet migrated to append_jsonl",
    ("preexisting_failures.py", "open-write"): "JSONL append; not yet migrated to append_jsonl",
    ("metrics_events.py", "open-write"): "JSONL append; not yet migrated to append_jsonl",
    ("queue_store.py", "open-write"): "queue JSONL append under the queue lock; not yet migrated to append_jsonl",
}


def _is_write_mode(node: ast.expr | None) -> bool:
    if node is None:
        return False
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return any(c in node.value for c in "wax+")
    return True  # non-literal mode: be conservative


def _open_mode(call: ast.Call) -> tuple[bool, ast.expr | None]:
    """Return ``(is_open_call, mode_node)`` for a call."""
    func = call.func
    index: int | None = None
    if isinstance(func, ast.Name) and func.id == "open":
        index = 1
    elif isinstance(func, ast.Attribute):
        base = func.value
        if func.attr == "open":
            if isinstance(base, ast.Name) and base.id == "os":
                return False, None
            index = 1 if isinstance(base, ast.Name) and base.id == "io" else 0
        elif func.attr == "fdopen" and isinstance(base, ast.Name) and base.id == "os":
            index = 1
    if index is None:
        return False, None
    for kw in call.keywords:
        if kw.arg == "mode":
            return True, kw.value
    if len(call.args) > index:
        return True, call.args[index]
    return True, None


def find_writes(source: str) -> list[tuple[int, str]]:
    """Return ``(line, kind)`` for each forbidden write primitive."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute):
                if func.attr == "write_text":
                    found.append((node.lineno, "write_text"))
                elif func.attr == "write_bytes":
                    found.append((node.lineno, "write_bytes"))
                elif func.attr == "replace" and isinstance(func.value, ast.Name) and func.value.id == "os":
                    found.append((node.lineno, "os.replace"))
            is_open, mode = _open_mode(node)
            if is_open and _is_write_mode(mode):
                found.append((node.lineno, "open-write"))
        elif isinstance(node, ast.ImportFrom):
            if node.module == "os" and any(a.name == "replace" for a in node.names):
                found.append((node.lineno, "os.replace"))
            if node.module == "fcntl":
                found.append((node.lineno, "fcntl"))
        elif isinstance(node, ast.Import):
            if any(a.name == "fcntl" for a in node.names):
                found.append((node.lineno, "fcntl"))
        elif isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == "fcntl":
                found.append((node.lineno, "fcntl"))
    return sorted(found)


def violations(module: str, source: str) -> list[str]:
    return [
        f"{module}:{line} {kind}"
        for line, kind in find_writes(source)
        if (module, kind) not in ALLOWED
    ]


def test_no_unlisted_direct_writes() -> None:
    found: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        found.extend(violations(rel, path.read_text(encoding="utf-8")))
    assert not found, "direct file writes outside ghdag.io:\n" + "\n".join(found)


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ('Path(p).write_text("x")', "write_text"),
        ('Path(p).write_bytes(b"x")', "write_bytes"),
        ('open(p, "w")', "open-write"),
        ('open(p, mode="a")', "open-write"),
        ('Path(p).open("w")', "open-write"),
        ('os.fdopen(fd, "w")', "open-write"),
        ("os.replace(a, b)", "os.replace"),
        ("from os import replace", "os.replace"),
        ("import fcntl", "fcntl"),
        ("from fcntl import flock", "fcntl"),
    ],
)
def test_scanner_reports_each_primitive(tmp_path: Path, source: str, kind: str) -> None:
    snippet = tmp_path / "snippet.py"
    snippet.write_text(source + "\n", encoding="utf-8")
    text = snippet.read_text(encoding="utf-8")
    assert kind in {k for _, k in find_writes(text)}
    assert violations("snippet.py", text)


@pytest.mark.parametrize(
    "source",
    [
        "open(p)",
        'open(p, "r")',
        'Path(p).open("rb")',
        'io.atomic_write_text(p, "x")',
        'atomic_write_bytes(p, b"x")',
        '"a".replace("a", "b")',
        "os.open(p, os.O_RDONLY)",
    ],
)
def test_scanner_ignores_reads_and_helpers(source: str) -> None:
    assert find_writes(source + "\n") == []


def test_allowed_entries_still_match() -> None:
    for (module, kind), reason in ALLOWED.items():
        text = (SRC / module).read_text(encoding="utf-8")
        assert kind in {k for _, k in find_writes(text)}, f"stale entry: {module} {kind}"
        assert reason.strip() and "\n" not in reason, f"bad reason for {module} {kind}"
