"""CJK diff helpers used outside the external_leak gate (nexus #3909, #8234)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from issuesmith.gates.worktree import cjk_added_lines, line_has_cjk

_CJK_WORD = chr(0x65E5) + chr(0x672C)
_FULLWIDTH_PAREN = chr(0xFF08) + "#1" + chr(0xFF09)
_HANGUL = chr(0xD55C)
_BACKSLASH = chr(92)


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(root), capture_output=True, check=True)


@pytest.fixture()
def repo(tmp_path: Path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-b", "main")
    _git(origin, "config", "user.email", "test@test.com")
    _git(origin, "config", "user.name", "Test")
    (origin / "old.py").write_text(f"# {_CJK_WORD} existing\n", encoding="utf-8")
    (origin / "keep.md").write_text("hello\n", encoding="utf-8")
    _git(origin, "add", "old.py", "keep.md")
    _git(origin, "commit", "-m", "init")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", str(origin), str(clone)], capture_output=True, check=True)
    _git(clone, "config", "user.email", "test@test.com")
    _git(clone, "config", "user.name", "Test")
    _git(clone, "checkout", "-b", "feat")
    return clone


def _commit(repo_path: Path, name: str, text: str) -> None:
    (repo_path / name).write_text(text, encoding="utf-8")
    _git(repo_path, "add", name)
    _git(repo_path, "commit", "-m", f"add {name}")


def test_line_has_cjk_literal_fullwidth_and_hangul() -> None:
    assert line_has_cjk("x = 1  # " + _CJK_WORD)
    assert line_has_cjk("see " + _FULLWIDTH_PAREN)
    assert line_has_cjk(_HANGUL)


def test_line_has_cjk_decodes_unicode_escapes() -> None:
    assert line_has_cjk("s = '" + _BACKSLASH + "u65e5'")
    assert line_has_cjk("s = '" + _BACKSLASH + "U0000672C'")


def test_line_has_cjk_accepts_ascii_and_latin_escapes() -> None:
    assert not line_has_cjk("plain ascii (#3909)")
    assert not line_has_cjk("s = '" + _BACKSLASH + "u00e9'")
    assert not line_has_cjk("")


def test_added_lines_only_reports_new_cjk(repo: Path) -> None:
    _commit(repo, "new.py", "x = 1\n# " + _CJK_WORD + "\ny = 2\n")
    hits = cjk_added_lines(repo, "main")
    assert hits == [("new.py", 2, "# " + _CJK_WORD)]


def test_existing_cjk_on_base_is_ignored(repo: Path) -> None:
    _commit(repo, "keep.md", "hello\nworld\n")
    assert cjk_added_lines(repo, "main") == []


def test_removed_cjk_is_not_reported(repo: Path) -> None:
    _commit(repo, "old.py", "# english now\n")
    assert cjk_added_lines(repo, "main") == []


def test_escaped_cjk_in_added_line_is_reported(repo: Path) -> None:
    _commit(repo, "esc.py", "WORD = '" + _BACKSLASH + "u65e5'\n")
    assert [h[:2] for h in cjk_added_lines(repo, "main")] == [("esc.py", 1)]


def test_git_failure_raises(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError):
        cjk_added_lines(tmp_path, "main")
