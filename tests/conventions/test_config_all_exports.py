"""Convention: names imported from issuesmith.config are listed in its __all__."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from issuesmith import config

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "issuesmith"


def _resolves_to_config(node: ast.ImportFrom, pkg_parts: tuple[str, ...]) -> bool:
    mod = node.module or ""
    if node.level == 0:
        return mod == "issuesmith.config"
    base = list(pkg_parts)
    if node.level > 1:
        base = base[: len(base) - (node.level - 1)]
    return ".".join([*base, *([mod] if mod else [])]) == "issuesmith.config"


def find_violations(
    source: str, pkg_parts: tuple[str, ...] = ("issuesmith",)
) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and _resolves_to_config(node, pkg_parts):
            if any(a.name == "*" or a.name not in config.__all__ for a in node.names):
                found.append((node.lineno, ast.unparse(node)))
    return sorted(found)


@pytest.mark.parametrize(
    "source",
    [
        "from issuesmith.config import _as_int",
        "from issuesmith.config import reset_config_cache",
        "from issuesmith.config import *",
        "from .config import _as_int",
    ],
)
def test_violations_detected(source: str) -> None:
    assert len(find_violations(source)) == 1


def test_public_import_allowed() -> None:
    assert find_violations("from issuesmith.config import ConfigError") == []


def test_tree_imports_only_public_config_names() -> None:
    hits: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC.parent)
        pkg = tuple(rel.parts[:-1])
        for line, text in find_violations(path.read_text(encoding="utf-8"), pkg):
            hits.append(f"{rel}:{line}: {text}")
    assert not hits, "\n".join(hits)


def test_all_has_no_private_or_excluded_names() -> None:
    assert not [n for n in config.__all__ if n.startswith("_")]
    for name in ("reset_config_cache", "DEFAULT_MERGE_METHOD", "DEFAULT_FORBIDDEN_PR_PATHS"):
        assert name not in config.__all__


def test_readme_row_matches_all() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Public API", 1)[1]
    row = next(
        line for line in section.splitlines() if line.startswith("| `issuesmith.config` |")
    )
    names = set(re.findall(r"`([^`]+)`", row.split("|")[2]))
    assert names == set(config.__all__)


def test_reset_config_cache_still_importable() -> None:
    from issuesmith.config import reset_config_cache

    assert callable(reset_config_cache)
