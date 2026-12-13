"""Step-side modules must not read or write phase records (#9890 AC10)."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.conventions._util import REPO_ROOT, SRC

_FORBIDDEN = frozenset({"project_issue", "reset_issue", "QueueStore", "raise_andon"})

# Exclusions documented here (no separate ledger file).
_EXCLUDE_UNDER_DEVELOP = {SRC / "lines" / "develop" / "hooks.py"}
_EXCLUDE_UNDER_VERBS = {SRC / "verbs" / "children.py"}


def _scan_targets() -> list[Path]:
    paths: list[Path] = [
        SRC / "ops" / "dispatch.py",
        SRC / "engine.py",
        SRC / "repair.py",
    ]
    paths.extend((SRC / "gates").rglob("*.py"))
    paths.extend((SRC / "lines" / "develop").glob("*.py"))
    paths.extend((SRC / "verbs").glob("*.py"))
    resolved_excl = {p.resolve() for p in _EXCLUDE_UNDER_DEVELOP | _EXCLUDE_UNDER_VERBS}
    out: list[Path] = []
    for path in paths:
        if not path.is_file():
            continue
        if path.resolve() in resolved_excl:
            continue
        out.append(path)
    return sorted(out)


def phase_record_violations(source: str) -> list[str]:
    """Return ``lineno: ref`` for each forbidden phase-record symbol in *source*."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in _FORBIDDEN:
                    out.append(f"{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                leaf = alias.name.split(".")[-1]
                if leaf in _FORBIDDEN:
                    out.append(f"{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.Name) and node.id in _FORBIDDEN:
            out.append(f"{node.lineno}: {node.id}")
        elif isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN:
            out.append(f"{node.lineno}: {node.attr}")
    return out


def test_step_side_modules_have_no_phase_record_refs():
    violations: list[str] = []
    for path in _scan_targets():
        rel = path.relative_to(REPO_ROOT)
        for item in phase_record_violations(path.read_text(encoding="utf-8")):
            violations.append(f"{rel}:{item}")
    assert violations == [], "forbidden phase-record refs:\n" + "\n".join(violations)


@pytest.mark.parametrize(
    "snippet",
    [
        "from issuesmith.ops.labels import project_issue",
        "from issuesmith.queue_store import QueueStore",
        "raise_andon(client, andon)",
        "reset_issue(client, 1)",
    ],
)
def test_phase_record_detector_finds_forbidden_refs(snippet: str):
    assert phase_record_violations(snippet), snippet
