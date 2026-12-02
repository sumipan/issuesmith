"""Convention test: issuesmith.yaml and tests must not name consumer repositories."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.conventions._util import REPO_ROOT

_ALLOWED_REPO_NAMES = frozenset(
    {
        "issuesmith",
        "ghdag",
        "host",
        "other",
        "unknown",
        "unknown-repo",
        "evil",
        "missing-external",
        "does-not-exist",
        "does-not-exist-zzzz-3168",
    }
)

_REPO_REF = re.compile(r"sumipan/([A-Za-z0-9_-]+)")
_TRACKING_REF = re.compile(r"sumipan/nexus#\d+(?![A-Za-z0-9_/#-])")


def consumer_repo_names(source: str) -> list[int]:
    """Return 1-indexed line numbers containing disallowed consumer repo references."""
    lines: list[int] = []
    for i, line in enumerate(source.splitlines(), 1):
        scrubbed = _TRACKING_REF.sub("", line)
        for match in _REPO_REF.finditer(scrubbed):
            if match.group(1) not in _ALLOWED_REPO_NAMES:
                lines.append(i)
                break
    return lines


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return path.read_text(encoding="utf-8", errors="replace")


def _scan_paths() -> list[Path]:
    root = Path(__file__).resolve()
    paths: list[Path] = [REPO_ROOT / "issuesmith.yaml"]
    for path in sorted((REPO_ROOT / "tests").rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts:
            continue
        if path.resolve() == root:
            continue
        paths.append(path)
    return paths


@pytest.mark.parametrize(
    "path",
    _scan_paths(),
    ids=lambda p: str(p.relative_to(REPO_ROOT)),
)
def test_no_consumer_repo_names_in_tree(path: Path) -> None:
    violations = consumer_repo_names(_read_text(path))
    assert violations == [], (
        f"{path.relative_to(REPO_ROOT)}: consumer repo names on lines {violations}"
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("sumipan/consumer", [1]),
        ("sumipan/nexus/pulls", [1]),
        ("sumipan/nexus#12suffix", [1]),
        ("sumipan/nexus#12/pulls", [1]),
        ("# Refs sumipan/nexus#12", []),
        ("sumipan/issuesmith", []),
        ("sumipan/ghdag.git", []),
    ],
)
def test_consumer_repo_names_examples(source: str, expected: list[int]) -> None:
    assert consumer_repo_names(source) == expected
